"""Paired offline Isabelle replays of complete archived draft bodies.

Purposive controls, not a random sample. No model, no update to original proofs.
"""
from collections import Counter
from pathlib import Path
import re
import tempfile

from typed import ci, native, ASSETS, RUN, FORBID, HERE, records, json, write, hashlib
# Short IDs must resolve to a unique checked request in this particular run.
CASES = {
    'main_seq2': ('main_seq', ['3f4de']),
    'main_dcut': ('main_kcut', ['4d1f5']),
    # c0080 49dcb has an abandoned proof and is excluded.
    'alpha_choose_assert': ('alpha_sched_assert',['9cb73','121e2']),
    'gamma_machine': ('main_mop',['fdd1b']),
    'beta_brun': ('gamma_bind',['73f39','c3f52','38d0a','62ae7','db870'])
}


def build(dest):
    cohort,sel,contents,scopes,attached,submitted,accepted,events=ci.read()
    lm,_=records(contents)
    index=[]
    rows=[]
    finished={e['probe_id'] for e in map(json.loads,open(RUN/'log/timeline.jsonl'))
              if e['event_type']=='probe_finished' and e['status']=='finished'}
    requests={e['probe_id']:e for e in events if e['event_type']=='probe_queued' and e['probe_id'] in finished}
    def put(run,fragment):
        assert not FORBID.search(fragment)
        (dest/(run+'.input')).write_text(fragment)
        index.append(run)
        return hashlib.sha256(fragment.encode()).hexdigest()
    for new,(old,samples) in CASES.items():
        other, = [p for p,n in lm if n==new]
        alt=lm[other,new][1]
        for key in samples:
            pid, = [pid for pid in requests if pid.startswith(key)]
            e=requests[pid]
            t=e['logical_target']
            parts,body=ci.read_request(e)
            outer='context begin interpretation Arch .\n'
            assert not parts and body.startswith(outer) and e['utc_ns'] < submitted[t]['utc_ns']
            assert other in scopes[t] and accepted[other]<submitted[t]['utc_ns']
            # One accepted proof switched from a locally renamed copy.
            name = 'gamma_bind2' if key=='db870' else old
            original, = [p for p,n in lm if n==old and p in scopes[t]]
            uses=list(ci.references(body,{name}))
            assert uses and new not in body
            final=ci.normalize(sel[t]['aux']+'\n'+sel[t]['proof'])
            lines=[]
            mod=body
            for q,n,i,_ in reversed(uses):
                assert not q and body[i:i+len(name)]==name
                j=body.count('\n',0,i)
                line=ci.normalize(body.splitlines()[j]).replace(name,old)
                assert line in final
                lines.append(j+1)
                mod=mod[:i]+new+mod[i+len(name):]
            raw=(RUN/'work/state'/e['lane']/pid/'input').read_bytes()
            ctx=chr(raw[33])
            assert ctx in '01'
            # Factor only at an outer command boundary. Context unchanged.
            start = ctx+outer+'\1'
            assert outer+body[len(outer):]==body
            added = start+alt+'\1'
            original_sha=put(key+'-orig',start+body[len(outer):])
            control_sha=put(key+'-add',added+body[len(outer):])
            swap_sha=put(key+'-swap',added+mod[len(outer):])
            rows.append(dict(target=t,high=int(t in cohort['groups']['high_probe']),probe=pid,
                original=original,name=old,draft_name=name,other=other,alternative=new,
                same_thread=int(e['thread_id']==submitted[t]['thread_id']),
                original_published_s=round((e['utc_ns']-accepted[original])/1e9,2),
                alternative_published_s=round((e['utc_ns']-accepted[other])/1e9,2),
                lines='|'.join(map(str,reversed(lines))),sites=len(uses),orig_sha=original_sha,
                add_sha=control_sha,swap_sha=swap_sha))
    # Direction test, proving a restatement of one contract with the other.
    for before,after,label in [('gamma_bind','beta_brun','covers'),('beta_brun','gamma_bind','reverse')]:
        goal, = [v[0] for (p,n),v in lm.items() if n==before]
        source, = [v[1] for (p,n),v in lm.items() if n==after]
        put(label,'1'+source+'\1'+goal+'by (rule '+after+', assumption)\n')
    (dest/'index').write_text('\n'.join(index)+'\n')
    return rows,index


def main():
    with tempfile.TemporaryDirectory() as tmp:
        dest=Path(tmp)/'samples'
        dest.mkdir()
        rows,index=build(dest)
        log=Path(tmp)/'trial.log'
        native.HERE=Path(native.__file__).resolve().parent
        try:
            native.invoke(ASSETS,RUN,dest,log,validate=True)
        except Exception:
            print(log.read_text()[-1200:])
            raise
        text=log.read_text()
    res={k:v for k,v in re.findall(r'(?m)^PM_VALIDATE (\S+) (\S+) ',text)}
    assert set(index)==res.keys()
    for r in rows:
        for case in ('orig','add','swap'):
            r[case]=res[r['probe'][:5]+'-'+case]
        print(r['target'],r['draft_name'],r['alternative'],r['sites'],r['orig'],r['add'],r['swap'])
    write('site-replay',rows)
    stats=dict(image=native.IMAGE,cases=len(rows),sites=sum(r['sites'] for r in rows),
               statuses=dict(Counter('/'.join(r[k] for k in ('orig','add','swap')) for r in rows)),
               covers=res['covers'],reverse=res['reverse'],details=re.findall(r'(?m)^PM_REASON .*$',text))
    print(stats)
    (HERE/'site-replay.json').write_text(json.dumps(stats,indent=2)+'\n')


if __name__=='__main__':
    main()
