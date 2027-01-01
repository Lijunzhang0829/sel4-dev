"""Build the verification-only runtime from source, without a campaign runner."""
import hashlib
import json
from pathlib import Path
import shutil

HERE = Path(__file__).resolve().parent
WORK = ("pm native.py pmtrace.py routing.py schedule.py heaps.py health.py "
        "batch.ML probe probe.ML probe-server resident.ML").split()


def install(root, spec, core, inventory):
    profile = spec['profile']
    work, task = root/'work', root/'task'
    (work/'state/probe').mkdir(parents=True)
    (work/'files').mkdir()
    (task/'bin').mkdir(parents=True)
    for name in WORK:
        shutil.copy2(HERE/name, work/name)
    shutil.copy2(core/'contracts.py', work/'contracts.py')
    for name in ['native.py','probe-server']:
        path = work/name
        s = path.read_text().replace('Semantic_Base',profile['parent'])
        if not profile['l4v']:
            s = s.replace('"-d", L4V, ','').replace('-d /sel4-project/verification/l4v ','')
        path.write_text(s)
    shutil.copy2(HERE/'settings',task/'settings')
    for name in ['native-gate','isabelle']:
        shutil.copy2(HERE/name,task/'bin'/name)
    gate = task/'bin/isabelle'
    check = ('set -eu\nfor heap in /parent-heaps/*/'+profile['parent']+'; do\n'
             '  echo "'+profile['heap']+'  $heap" | sha256sum --check --status || '
             '{ echo "Parent heap mismatch" >&2; exit 1; }\ndone\n')
    gate.write_text(gate.read_text().replace('exec /task',check+'exec /task'))
    (task/'probe-imports').write_text('\n'.join(imp+' '+' '.join(ctx)
                                               for imp,ctx in profile['roots']))
    (task/'profile.json').write_text(json.dumps(profile,indent=2))
    (task/'verification-only').write_text('1\n')
    spec['runtime'] = hashlib.sha256(json.dumps(inventory(root),sort_keys=True).encode()).hexdigest()
    spec['benchmark_id'] = hashlib.sha256(json.dumps(spec,sort_keys=True).encode()).hexdigest()
    (task/'benchmark.json').write_text(json.dumps(spec,indent=2))
