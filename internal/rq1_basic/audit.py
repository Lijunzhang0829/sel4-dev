"""Verify the four production stages and smoke evidence, then package only those stages."""
import json
import re
import tempfile
import zipfile
from pathlib import Path

from stage import DEFAULT, PROFILES, PIN, sha, stage
from verify_stage import verify

data=DEFAULT/'rq1-data'
logs=data/'evidence'
result={'basic_zip_sha256': PIN, 'datasets': {}, 'logs': {}}


def evidence(filename, *markers):
    raw=(logs/filename).read_bytes()
    text=raw.decode()
    for marker in markers:
        if marker not in text:
            raise ValueError((filename,marker))
    result['logs'][filename]=sha(raw)
    return text


for name in PROFILES:
    current=data/'basic'/name
    verify(current,name)
    with tempfile.TemporaryDirectory() as tmp:
        fresh=Path(tmp)/name
        stage(name,fresh)
        if (fresh/'manifest.json').read_bytes()!=(current/'manifest.json').read_bytes():
            raise ValueError('stage drift '+name)
    spec=json.loads((current/'task/benchmark.json').read_bytes())
    test='basic-refine-final.log' if name=='refine' else f'basic-{name}.log'
    smoke=evidence(test, 'PASS '+name,'PROBE_FINISHED','PROBE_ERROR Undefined fact',
                   '*** Undefined fact','check-batch Refine_Proofs passed','2 checked, 2 selected',
                   'Built selection:')
    contexts=evidence(f'contexts-{name}.log','PASS contexts '+name)
    ids=re.findall(r'^Open (\w+)$',contexts,re.M)
    if len(ids)!=contexts.count(' partial ') or not ids:
        raise ValueError(name)
    if name in ('cisc','echronos'):
        evidence(f'full-{name}.log','build Refine_Proofs passed','0 checked, 0 selected')
    result['datasets'][name]=dict(count=len(spec['contracts']),benchmark_id=spec['benchmark_id'],
        manifest_sha256=sha((current/'manifest.json').read_bytes()),real_targets_opened=ids,
        smoke_selected=re.findall(r'^selected (\w+) from ',smoke,re.M),
        smoke_only_fixtures=name in ('refine','crefine'))
evidence('probe-dep.log','PASS cross-theory')
archive=data/'basic-isabelle.zip'
with zipfile.ZipFile(archive,'w',compression=zipfile.ZIP_DEFLATED) as z:
    for name in PROFILES:
        for path in sorted((data/'basic'/name).rglob('*')):
            z.write(path,path.relative_to(data/'basic'))
with zipfile.ZipFile(archive) as z:
    if z.testzip() or any(p.split('/')[0] not in PROFILES for p in z.namelist()):
        raise ValueError('archive')
result['archive_sha256']=sha(archive.read_bytes())
result['total']=sum(row['count'] for row in result['datasets'].values())
(logs/'basic-audit.json').write_text(json.dumps(result,indent=2)+'\n')
print(result['total'],result['archive_sha256'])
