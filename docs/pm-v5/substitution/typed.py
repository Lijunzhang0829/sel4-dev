"""Recover and compare typed Isabelle statements offline, never commit a result."""
import csv
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
import re
import sys
import tempfile

import citations as ci
from citations import ab, HERE, ROOT as RUN, write
REPO = HERE.parents[2]
sys.path.insert(0,str(REPO/'regen/v5/offline_reuse'))
import native
from prepare import FORBID
ASSETS = REPO.parent/'semantic-base-repository-planning/reports/regen/ours-refine-astra-low48h-machine-a-20261202-001/dataset/checker-assets'
native.HERE = HERE
from local_drafts import PROOF


def records(contents):
    lemmas,defs = {},{}
    for p,v in contents.items():
        code, display = ci.mask_syntax(v['aux'],keep_cartouches=True)
        spans = list(ab.COMMAND.finditer(code))
        for i,span in enumerate(spans):
            end = spans[i+1].start() if i+1<len(spans) else len(code)
            fragment = display[span.start():end].strip()+'\n'
            m = ab.WORD.match(fragment[len(span[1]):].strip())
            assert m
            n = m[0]
            if span[1] in ('definition','abbreviation'):
                assert n not in defs
                defs[n]=(p,fragment)
            elif span[1]=='lemma':
                start = PROOF.search(code,span.end(),end).start()
                head = display[span.start():start].strip()+'\n'
                lemmas[p,n]=head,fragment
    assert len(lemmas)==2897 and len(defs)==380
    return lemmas,defs


def envs(contents,scopes):
    spec = {s['id']:s for s in json.loads((RUN/'task/benchmark.json').read_bytes())['contracts']}
    lemmas,defs = records(contents)
    st,proof = ci.statements(contents)
    assert st.keys()==lemmas.keys()
    env = {}
    for (p,n),(head,_) in lemmas.items():
        pre = {}
        def visit(code):
            for x in sorted(set(ab.WORD.findall(code)) & defs.keys()):
                if x in pre: continue
                q,text = defs[x]
                if q!=p and q not in scopes[p]: continue
                pre[x]=None
                visit(text)
                del pre[x]
                pre[x]=text
        visit(head)
        ctx = spec[p]['context'] if p in spec else (['context begin interpretation Arch .'] if contents[p]['arch'] else [])
        frame = '\n'.join(ctx or ['context begin'])+'\n'+''.join(pre.values())
        assert not FORBID.search(head+frame), (n, head)
        env[p,n]=frame
    return lemmas,env


def build(dst,lemmas,env):
    ids, frames = {},{}
    idx = []
    for i,key in enumerate(sorted(lemmas)):
        label = '%04d'%i
        frame = env[key]
        fid = frames.setdefault(frame,'f%04d'%len(frames))
        ids[label]=key
        (dst/(fid+'.def')).write_text(frame)
        (dst/(label+'.head')).write_text(lemmas[key][0])
        idx.append(label+' '+fid)
    (dst/'index').write_text('\n'.join(idx)+'\n')
    print('statements',len(idx),'contexts',len(frames),flush=True)
    return ids


def run():
    cohort,selected,contents,scopes,attached,submitted,accepted,events=ci.read()
    lemmas,env=envs(contents,scopes)
    with tempfile.TemporaryDirectory() as tmp:
        dst=Path(tmp)/'samples'
        dst.mkdir()
        ids=build(dst,lemmas,env)
        log=Path(tmp)/'run.log'
        try:
            native.invoke(ASSETS,RUN,dst,log)
        except Exception:
            print(log.read_text()[-1400:])
            raise
        data=log.read_text()
    ok,skipped,edges = {},{},{}
    for line in data.splitlines():
        if line.startswith('PM_OK '):
            _,label,count=line.split()
            ok[ids[label]]=int(count)
        if line.startswith('PM_SKIP '):
            _,label,msg=line.split(' ',2)
            skipped[ids[label]]=msg
        if line.startswith('PM_EDGE '):
            _,i,j,kind=line.split()
            edges[ids[i],ids[j]]=kind
    assert len(ok)+len(skipped)==len(ids)
    hashed=lambda x: hashlib.sha256(x.encode()).hexdigest()
    write('typed-declarations',[dict(provider=p,name=n,header_sha256=hashed(lemmas[p,n][0]),
           context_sha256=hashed(env[p,n]),premises=ok.get((p,n),''),error=skipped.get((p,n),'')) for p,n in sorted(lemmas)])
    output=[]
    for (b,a),mode in sorted(edges.items()):
        rev=edges.get((a,b),'')
        kind='mutual' if rev else ('fewer' if mode=='fewer' else 'specialization')
        output.append(dict(provider=a[0],name=a[1],other=b[0],alternative=b[1],match=mode,reverse=rev,
                           relation=kind,newer=int(accepted[b[0]]>accepted[a[0]]),
                           same_context=int(env[a]==env[b]),presumes_source=int(a[0] in scopes[b[0]]),
                           old_premises=ok[a],alt_premises=ok[b],
                           original_statement=ci.normalize(lemmas[a][0]),other_statement=ci.normalize(lemmas[b][0])))
    write('typed-pairs',output)
    print('parsed',len(ok),'excluded',len(skipped),list(skipped.items())[:3])
    print(Counter((x['relation'],x['same_context']) for x in output))


if __name__=='__main__':
    run()
