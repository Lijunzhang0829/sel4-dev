"""At each historical release, try one earlier green draft from the alerted thread."""
import argparse
import json
from collections import defaultdict, Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import pilot as p
from supplement import merge, read
import replay

def build():
    batches=defaultdict(dict)
    for r in read('rebind-alerts'):
        if r['trigger']=='publication':
            key=(r['target'],r['thread'],int(r['utc_ns']))
            assert r['name'] not in batches[key]
            batches[key][r['name']]=r['provider']
    cohort,sel,contents,scopes,attached,submit,pub,events=p.c.read()
    spec={s['id']:s for s in json.loads((p.ROOT/'task/benchmark.json').read_bytes())['contracts']}
    done={x['probe_id']:x for x in map(json.loads,(p.ROOT/'log/timeline.jsonl').read_bytes().splitlines()) if x['event_type']=='probe_finished'}
    minimal=p.catalog(contents,scopes,spec)
    st,_=p.c.statements(contents)
    log=[]
    cases=[]
    for (t,thread,when),available in sorted(batches.items(),key=lambda row:row[0][2]):
        assert all(pub[q]==when and t not in scopes[q] for q in available.values())
        history=[e for e in events if e['event_type']=='probe_queued' and e['logical_target']==t
                 and e['thread_id']==thread and e['probe_purpose'] in ('proof','helper')
                 and done[e['probe_id']]['utc_ns']<when and done[e['probe_id']]['status']=='finished']
        row=dict(target=t,thread=thread,release_ns=when,alerts=len(available),green=len(history),probe='',
                 status='no finished named draft',candidate_count=0,blocked='',chars=0)
        log.append(row)
        for e in reversed(history):
            parts,b=p.read_request(e)
            cs=[a for a in p.candidates(b) if a['name'] in available and a['used']]
            if not cs:continue
            pid=e['probe_id']
            row.update(probe=pid,candidate_count=len(cs))
            if parts or p.ty.FORBID.search(b):
                row.update(status='prefix or unsupported')
                break
            raw=(p.ROOT/'work/state'/e['lane']/pid/'input').read_bytes()
            ctx=chr(raw[33])
            nodes={}
            names=[]
            suppliers=[]
            dropped=b
            for a in cs:
                n=a['name']
                q=available[n]
                if p.aa.compare(a['values'],st[q,n])!='same_body' or sum(z['name']==n for z in p.candidates(b))!=1:
                    row['blocked']+=n+' '
                    continue
                names.append(n)
                suppliers.append(q)
                nodes.update(minimal(q,n))
                dropped=next(k['stripped'] for k in p.candidates(dropped) if k['name']==n)
            if not names:
                row.update(status='no strict match')
                break
            assert all(pub[u]<=when for u,_ in nodes)
            src=''.join(nodes.values())+'thm '+' '.join(names)+'\n'
            row.update(chars=len(src))
            if len(src)>24000 or p.ty.FORBID.search(src):
                row.update(status='supplier limit')
                break
            try:dropped,merged=merge(dropped,src)
            except ValueError as er:
                row.update(status=str(er))
                break
            row.update(status='paired')
            # Score timing only after selecting by publication and pre-release inputs.
            info=dict(probe=pid,target=t,group='delayed',high=int(t in cohort['groups']['high_probe']),
                      core=int(t in cohort['groups']['both']),name='|'.join(names),match='same_body',seen='',
                      status='paired',provider='|'.join(suppliers),version='|'.join(p.aa.version(q,contents) for q in suppliers),
                      slice_hash=p.sha(src),drop_hash=p.sha(dropped),original_hash=p.sha(b),labels=len(names),
                      slice_count=len(nodes),slice_bytes=len(src.encode()),merged='|'.join(merged),
                      release_ns=when,lead_s=round((submit[t]['utc_ns']-when)/1e9,3),
                      draft_age_s=round((when-e['utc_ns'])/1e9,3))
            cases.append((info,ctx,b,({'stripped':dropped},(suppliers[0],names[0]),nodes,src,None)))
            break
    p.write('delayed-screen',log)
    p.write('delayed-probes',[x[0] for x in cases])
    assert len({r['probe'] for r,*_ in cases})==len(cases)
    print(Counter(r['status'] for r in log))
    print([(r['target'],r['labels'],r['slice_bytes'],r['lead_s']) for r,*_ in cases])
    return cases

if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--prepare',action='store_true')
    cli.add_argument('--long',action='store_true',help='repeat all timed-out pairs under a common 120 s cap')
    cli.add_argument('--work',type=Path)
    args=cli.parse_args()
    cases=build()
    if not args.prepare:
        with TemporaryDirectory() as tmp:
            work=args.work or Path(tmp)
            if args.work:work.mkdir()
            if args.long:
                retry={r['probe'] for r in read('delayed-native')
                       if any(r[k+'_code']=='timeout' for k in 'ODSV')}
                cases=[c for c in cases if c[0]['probe'] in retry]
                if not cases:
                    print('No timed out pairs to replay')
                    raise SystemExit(0)
                original=(p.HERE/'assess.ML').read_text()
                assert original.count('Time.fromSeconds 32')==1
                (work/'assess.ML').write_text(original.replace('Time.fromSeconds 32','Time.fromSeconds 120'))
                p.native.HERE=work
            data,peak=replay.lane(0,cases,work)
            p.write('delayed-long' if args.long else 'delayed-native',data)
            print(peak,Counter(tuple(r[k+'_code'] for k in 'ODSV') for r in data))
