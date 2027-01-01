"""Check the frozen target templates and statements against a fresh archive extraction."""
from pathlib import Path
import json
import re
import tarfile
import hashlib

archive=Path('ae.tgz')
spec=json.loads(Path('dataset/task/benchmark.json').read_text())
assert hashlib.sha256(archive.read_bytes()).hexdigest()==spec['archive']
count=0
with tarfile.open(archive) as tar:
    for name in spec['templates']:
        raw=tar.extractfile('osdi23-paper114-ae-artifact/verification/SeKVMProof/Proof/'+name).read().decode()
        template=(Path('dataset/task/templates')/name).read_text()
        rows=[r for r in spec['contracts'] if r['file']==name]
        assert len(rows)==len(re.findall(r'(?m)^ *Proof\.',raw))
        for g in rows:
            assert g['statement'] in raw
            assert g['statement'].split()[1].rstrip(':')==g['name']
            assert template.count('(* PM:'+g['id']+' *)')==1
            begin=sum(map(len,raw.splitlines(True)[:g['line']-1]))
            assert raw[begin:].lstrip().startswith(g['statement'])
        for g in reversed(rows):
            begin=sum(map(len,raw.splitlines(True)[:g['line']-1]))
            end=raw.index('Qed.',begin)+4
            raw=raw[:begin]+'(* PM:'+g['id']+' *)'+raw[end:]
            count+=1
        assert raw==template,name
assert count==851
print('FROZEN_SOURCE_OK',count)
