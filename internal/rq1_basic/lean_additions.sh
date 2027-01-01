set -eu
python3 -u - <<'PY'
import json,subprocess as sp
from pathlib import Path
x=Path('/baseline.jsonl').exists()
cases={'x0079':'rfl','x0237':'rfl'} if x else {'map':'Std.DHashMap.isEmpty_empty','set':'rfl'}
def check(k):
    Path(k).write_text(cases[k])
    return sp.check_output(['./pm','check',k,k],text=True).split()[0]
keys={k:check(k) for k in cases}
jobs={k:sp.Popen(['./pm','accept',v],stderr=sp.PIPE,text=True) for k,v in keys.items()}
errors={k:p.communicate(timeout=20)[1] for k,p in jobs.items()}
conflicts=[k for k,p in jobs.items() if p.returncode]
assert len(conflicts)==int(x),errors
for k in conflicts:
    assert 'selection changed' in errors[k]
    sp.check_call(['./pm','accept',check(k)])
out=json.loads(sp.check_output(['./pm','export']))
assert {k:v['proof'] for k,v in out.items()}==cases
print('PASS disjoint additions, retries',len(conflicts))
PY
