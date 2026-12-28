"""Preflight exact overlaps, and optionally bind all named assumptions together."""
from collections import Counter, defaultdict
from pathlib import Path
import argparse
import csv
import json
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor

import pilot as p
import replay

def spans(text):
    code=p.c.mask_syntax(text)[0]
    marks=list(p.c.ab.COMMAND.finditer(code))
    result={}
    for i,m in enumerate(marks):
        if m[1] not in ('lemma','theorem','corollary','definition','abbreviation','lemmas'):
            continue
        end=marks[i+1].start() if i+1<len(marks) else len(text)
        n=p.c.ab.WORD.match(code[m.end():end].strip())
        if n:
            result.setdefault(n[0],[]).append((m.start(),end,text[m.start():end].strip()))
    return result

def merge(drop,src):
    """Never collapse based on name alone, or collapse whitespace inside quoted terms."""
    lhs,rhs=spans(drop),spans(src)
    collisions=[]
    for n in lhs.keys() & rhs.keys():
        if len(lhs[n])!=1 or len(rhs[n])!=1:
            raise ValueError('ambiguous '+n)
        a,b,statement=lhs[n][0]
        if p.c.ab.TOKENS.findall(statement)!=p.c.ab.TOKENS.findall(rhs[n][0][2]):
            raise ValueError('not identical '+n)
        collisions.append((a,b,n))
    for a,b,n in sorted(collisions,reverse=True):
        drop=drop[:a]+'\n'*drop[a:b].count('\n')+drop[b:]
    return drop,sorted(n for _,_,n in collisions)

def overlaps():
    cases,_=p.prepare()
    result=[]
    for r,ctx,b,choice in cases:
        if not choice:continue
        cand,key,nodes,src,head=choice
        body,names=merge(cand['stripped'],src)
        if names:
            new=dict(cand,stripped=body)
            entry=dict(r,drop_hash=p.sha(body),merged='|'.join(names),n_merged=len(names))
            result.append((entry,ctx,b,(new,key,nodes,src,head)))
    return result

def read(name):
    with (p.HERE/(name+'.csv')).open() as f:return list(csv.DictReader(f))

def complete():
    """Whole-context trial. No final consumer/provider edges used to select cases."""
    counts={x['probe']:x for x in read('inventory-probes') if int(x['labels']) and x['labels']==x['display_same_body']}
    cohort,sel,contents,scopes,attached,submit,pub,events=p.c.read()
    spec={s['id']:s for s in json.loads((p.ROOT/'task/benchmark.json').read_bytes())['contracts']}
    done={x['probe_id']:x['status'] for x in map(json.loads,(p.ROOT/'log/timeline.jsonl').read_bytes().splitlines()) if x['event_type']=='probe_finished'}
    minimal=p.catalog(contents,scopes,spec)
    st,_=p.c.statements(contents)
    for t,s in spec.items():
        head=s['statement']
        m=re.search(r"\b(?:lemma|theorem|corollary)\s+([\w']+)",head)
        assert m and m[1]==s['name']
        st[t,s['name']]=tuple(p.c.ab.TOKENS.findall(head[m.end():]))
    byname=defaultdict(list)
    for key in st:byname[key[1]].append(key)
    stats=Counter()
    result=[]
    seen=set()
    trace=[]
    for e in events:
        if e['event_type']!='probe_queued' or e['probe_id'] not in counts:continue
        pid=e['probe_id']
        if done[pid]!='finished':continue
        t=e['logical_target']
        raw=(p.ROOT/'work/state'/e['lane']/pid/'input').read_bytes()
        ctx=chr(raw[33])
        parts,b=p.read_request(e)
        dropped=b
        n=int(counts[pid]['labels'])
        nodes={}
        suppliers=[]
        names=[]
        rec=dict(probe=pid,target=t,n=n,status='',reason='')
        trace.append(rec)
        try:
            if parts:raise ValueError('prefix')
            if t in seen:raise ValueError('repeat goal')
            if p.ty.FORBID.search(b):raise ValueError('unsupported')
            if len(list(p.candidates(b)))!=n:raise ValueError('unsupported binding')
            for _ in range(n):
                cand=next(p.candidates(dropped),None)
                if not cand:raise ValueError('parse')
                nm=cand['name']
                keys=[k for k in byname[nm] if pub[k[0]]<e['utc_ns'] and k[0]!=t and t not in scopes[k[0]]]
                if len(keys)!=1 or nm in names:raise ValueError('ambiguous')
                key=keys[0]
                if p.aa.compare(cand['values'],st[key]) not in ('same_body','same_body_with_types','variable_spelling','obtains'):
                    raise ValueError('formula mismatch')
                names.append(nm)
                suppliers.append(key[0])
                nodes.update(minimal(*key))
                dropped=cand['stripped']
            if any(p.BIND.search(x['content']) for x in p.BLOCK.finditer(p.c.mask_syntax(dropped)[0])):
                raise ValueError('bindings remain')
            if not all(pub[q]<e['utc_ns'] for q,_ in nodes):raise ValueError('future dependency')
            src=''.join(nodes.values())+'thm '+' '.join(names)+'\n'
            if len(src)>24000 or p.ty.FORBID.search(src):raise ValueError('supplier limit')
            dropped,merged=merge(dropped,src)
            info=dict(probe=pid,target=t,group='whole',high=int(t in cohort['groups']['high_probe']),
                      core=int(t in cohort['groups']['both']),name='|'.join(names),match='all',seen=1,
                      status='paired',provider='|'.join(suppliers),version='|'.join(p.aa.version(q,contents) for q in suppliers),
                      slice_hash=p.sha(src),drop_hash=p.sha(dropped),original_hash=p.sha(b),labels=n,
                      slice_count=len(nodes),slice_bytes=len(src.encode()),merged='|'.join(merged),n_merged=len(merged))
            result.append((info,ctx,b,({'stripped':dropped},key,nodes,src,None)))
            seen.add(t)
            rec['status']='paired'
        except ValueError as err:
            rec.update(status='skip',reason=str(err))
        stats[rec['reason'] or 'paired']+=1
    p.write('whole-screen',trace)
    print(stats,flush=True)
    return result

def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--prepare',action='store_true')
    cli.add_argument('--work',type=Path)
    args=cli.parse_args()
    groups={'merge':overlaps(),'whole':complete()}
    for name,cases in groups.items():
        p.write(name+'-probes',[c[0] for c in cases])
        print(name,len(cases),[(c['target'],c.get('labels',1),c['n_merged']) for c,*_ in cases],flush=True)
    if args.prepare:return
    with tempfile.TemporaryDirectory() as tmp:
        work=args.work or Path(tmp)
        if args.work:work.mkdir()
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs={n:pool.submit(replay.lane,i,cases,work) for i,(n,cases) in enumerate(groups.items())}
            for n,j in jobs.items():
                rows,peak=j.result()
                p.write(n+'-native',rows)
                print(n,peak,Counter(tuple(r[k+'_code'] for k in 'ODSV') for r in rows))
if __name__=='__main__':
    main()
