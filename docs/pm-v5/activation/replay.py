"""Three-arm offline replay of historical requests. A supplier is verified separately."""
import argparse
import tempfile
import re
import json
import hashlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pilot as p

def materialize(directory, cases):
    index=[]
    for r,ctx,body,choice in cases:
        key = r['probe']
        index.append(key)
        extra = int(body.startswith(p.ARCH))
        def suffix(text):
            if extra:
                assert text.startswith(p.ARCH)
                return text[len(p.ARCH)-1:]
            return text
        fields=dict(level=str(int(ctx)+extra),orig=suffix(body),name='')
        if choice:
            cand,k,nodes,src,_ = choice
            assert p.sha(src) == r['slice_hash'] and p.sha(cand['stripped']) == r['drop_hash']
            fields.update(name=k[1],source=src,drop=suffix(cand['stripped']))
        for f,v in fields.items():
            (directory/(key+'.'+f)).write_text(v)
    (directory/'index').write_text('\n'.join(index)+'\n')

def lane(i,cases,work):
    data=work/('data'+str(i))
    data.mkdir()
    materialize(data,cases)
    out=work/('lane'+str(i)+'.log')
    try:
        p.native.invoke(p.ty.ASSETS,p.ROOT,data,out)
    except Exception:
        if out.exists():print(out.read_text(errors='replace')[-1800:])
        raise
    log=out.read_text(errors='replace')
    result={}
    for pid,tag,code,seconds in re.findall(r'^PM_RESULT (\w+) (\w) (\w+) ([.\d]+)',log,re.M):
        assert (pid,tag) not in result
        result[pid,tag]={'code':code, 'seconds':seconds, 'detail':''}
    for pid,tag,why in re.findall(r'^PM_REASON (\w+) (\w) (.*)',log,re.M):
        result[pid,tag]['detail']=re.sub(r'[\x00-\x1f]','',why)[:400]
    rows=[]
    for info,*_,choice in cases:
        key=info['probe']
        assert (key,'O') in result
        assert bool(choice)==((key,'D') in result)==((key,'S') in result)
        assert ((key,'V') in result)==(result.get((key,'S'),{}).get('code')=='theory')
        row={k:info[k] for k in ['probe','target','group','high','core','name','match','seen','status']}
        for a in 'ODSV':
            z=result.get((key,a),{})
            row.update({a+'_'+k:z.get(k,'') for k in ('code','seconds','detail')})
        rows.append(row)
    return rows, int(re.search(r'^PM_MEMORY (\d+)',log,re.M)[1])

def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--work',type=Path,help='new directory for the ephemeral samples and docker logs')
    cli.add_argument('--lanes',type=int,choices=(1,2),default=2)
    args=cli.parse_args()
    cases,stats=p.prepare()
    p.save(cases,stats)
    with tempfile.TemporaryDirectory() as tmp:
        work=args.work or Path(tmp)
        if args.work:work.mkdir()
        with ThreadPoolExecutor(max_workers=args.lanes) as pool:
            jobs=[pool.submit(lane,i,cases[i::args.lanes],work) for i in range(args.lanes)]
            parts=[j.result() for j in jobs]
    table={r['probe']:r for rows,peak in parts for r in rows}
    data=[table[info['probe']] for info,*_ in cases]
    p.write('native',data)
    details=dict(image=p.native.IMAGE,peaks_bytes=[peak for rows,peak in parts],
                 hashes={s:hashlib.sha256((p.HERE/s).read_bytes()).hexdigest()
                         for s in ('assess.ML','pilot.py','replay.py','probes.csv','native.csv')})
    (p.HERE/'native.json').write_text(json.dumps(details,indent=2)+'\n')
    print(Counter(tuple(x[k] for k in ('group','O_code','D_code','S_code','V_code')) for x in data))

if __name__=='__main__':
    main()
