"""Pinned contract sources and Isabelle context configuration."""
import hashlib
import json
from pathlib import Path
import re

PROFILES = json.loads(Path(__file__).with_name("profiles.json").read_bytes())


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
    return dict(contracts=rows,profile=p,base_import=base,source_sha256=p['source'])
