"""Compile a pinned Basic distribution into a fresh, dataset-bound stage."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
DEFAULT = Path('reports/pm-internal')
PIN = '19b46a68484c9158bd77774002a2114a23598adf828c0a26f99c44bab7d6f6e1'
PROFILES = json.loads((HERE/'profiles.json').read_bytes())


def sha(b):
    return hashlib.sha256(b).hexdigest()


def repair_og_index(rows):
    """Isabelle2016-1 parsed antiquoted op < as the less-than function."""
    target, = [r for r in rows if r['id']=='t0210']
    s = target['statement']
    before = r"\<lbrace>\<acute>op < "
    after = r"\<rbrace>."
    if s.count(before)!=1 or s.count(after)!=1:
        raise ValueError('unexpected OG_More term')
    target['statement'] = s.replace(before,'{i. i < ').replace(after,'}.')


def spec_for(name, data, fixture=False, *, correct_og=False):
    p = dict(PROFILES[name], name=name)
    fixed = p['format']=='fixed'
    src = data/('public' if fixed else 'semantic')/name/('benchmark.json' if fixed else 'contracts.json')
    raw = src.read_bytes()
    if sha(raw)!=p['source']:
        raise ValueError('unexpected contract source')
    base = p['parent']+'.'+p['root']
    doc = json.loads(raw)
    rows = doc['contracts']
    if doc.get('base_import',base)!=base or len(rows)!=p['count']:
        raise ValueError('wrong dataset binding')
    if correct_og:
        if name!='echronos':
            raise ValueError('OG index repair requires echronos')
        repair_og_index(rows)
        p['revision']='og-index-v2'
        p['contracts_sha256']=sha(json.dumps(rows,sort_keys=True).encode())
    for r in rows:
        r.setdefault('import',base)
        r.setdefault('source_id',r['id'])
        if not fixed:
            m = re.match(r'\w+\s+([^\s:\["]+)\s*(?:\[|:)',r['statement'])
            r.update(name=m[1] if m else r['id'], anonymous=not m)
    if fixture:
        p['smoke_only']=True
        for i in range(2):
            key='c999'+str(i)
            rows.append(dict(id=key,source_id=key,name='fixture'+str(i),
                             statement=f'lemma fixture{i}: "True"',context=p['default_context'],
                             **{'import':base}))
    p['imports']=[base]+sorted({r['import'] for r in rows}-{base})
    p['roots']=[[imp,[]] for imp in p['imports']]+[[base,ctx] for ctx in p['preload']]
    if len(p['roots'])>79 or len({r['id'] for r in rows})!=len(rows):
        raise ValueError('invalid probe index or duplicate ID')
    spec=dict(contracts=rows,profile=p,base_import=base,source_sha256=p['source'],
              adapter=sha((HERE/'basic.patch').read_bytes()),basic=PIN)
    spec['benchmark_id']=sha(json.dumps(spec,sort_keys=True).encode())
    return src,spec


def stage(name,out,root=DEFAULT,fixture=False,*,correct_og=False):
    src,spec=spec_for(name,root/'rq1-data',fixture,correct_og=correct_og)
    profile=spec['profile']
    archive=root/'basic-baseline/harness-basic-fixed-v5.zip'
    if sha(archive.read_bytes())!=PIN:
        raise ValueError('Basic archive changed')
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(['unzip','-q',archive,'-d',tmp],check=True)
        subprocess.run(['patch','--fuzz=0','-s','-p1','-i',HERE/'basic.patch'],cwd=tmp,check=True)
        folder=Path(tmp)/'regen/v5'
        for rel in ['work/native.py','work/probe-server']:
            path=folder/rel
            s=path.read_text().replace('Semantic_Base',profile['parent'])
            if not profile['l4v']:
                s=s.replace('"-d", L4V, ','').replace('-d /sel4-project/verification/l4v ','')
            path.write_text(s)
        gate=folder/'task/bin/isabelle'
        check = 'set -eu\n' + (
            'for heap in /parent-heaps/*/'+profile['parent']+'; do\n'
            '  echo "'+profile['heap']+'  $heap" | sha256sum --check --status || { echo "Parent heap mismatch" >&2; exit 1; }\n'
            'done\n')
        gate.write_text(gate.read_text().replace('exec /task',check+'exec /task'))
        loader=importlib.util.spec_from_file_location('basic_stage',folder/'base.py')
        module=importlib.util.module_from_spec(loader)
        loader.loader.exec_module(module)
        module.benchmark=lambda _:spec

        def configure(task):
            (task/'probe-imports').write_text('\n'.join(imp+' '+' '.join(ctx)
                                                    for imp,ctx in profile['roots']))
            (task/'profile.json').write_text(json.dumps(profile,indent=2))
            with (task/'PROMPT.md').open('a') as f:
                f.write(f'\nDataset {name}. Use the original IDs. See /task/profile.json.\n')
                for r in spec['contracts']:
                    if r.get('requires'):
                        f.write(f"{r['id']} requires selected --dep {' '.join(r['requires'])}.\n")
        module._stage(src,out,module.BASIC,configure)
    print(name,len(spec['contracts']),spec['benchmark_id'],out)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('dataset',choices=PROFILES)
    parser.add_argument('output',type=Path)
    parser.add_argument('--root',type=Path,default=DEFAULT)
    parser.add_argument('--smoke-only',action='store_true')
    parser.add_argument('--correct-og',action='store_true')
    a=parser.parse_args()
    stage(a.dataset,a.output,a.root,a.smoke_only,correct_og=a.correct_og)
