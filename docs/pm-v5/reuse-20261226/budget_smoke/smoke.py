"""Offline, bounded feedback smoke test on fixed Refine fragments. No LLM calls."""
import csv
import hashlib
import json
from pathlib import Path
import re
import argparse
import sys
from collections import Counter

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
STAGE = ROOT/'reports/proofmason-refine-reuse-a6-auto-8h-20261226-001'
ASSETS = ROOT.parent/'semantic-base-repository-planning/reports/regen/ours-refine-astra-low48h-machine-a-20261202-001/dataset/checker-assets'
TOOLS = ROOT/'regen/v5/offline_reuse'
sys.path.insert(0,str(TOOLS))
import native
from prepare import FORBID


def read(p):
    return json.loads(p.read_bytes())


def save(p,obj):
    p.write_text(json.dumps(obj,sort_keys=True,indent=2)+'\n')


def digest(txt):
    return hashlib.sha256(txt.encode()).hexdigest()


def block(text,n):
    m, = re.finditer(r'(?m)^(?:lemma|definition) '+re.escape(n)+r'(?=:|\s)',text)
    part = re.split(r'(?m)^(?:lemma|definition|abbreviation|lemmas|declare|context)\s',
                    text[m.end():],maxsplit=1)[0]
    return m[0]+part.rstrip()+'\n'


def split(code):
    parts=re.split(r'\s+(?=(?:proof|apply|by|unfolding|using)\b)',code,maxsplit=1)
    assert len(parts)==2 and parts[0].count('"')%2==0,code[:70]
    return parts


def inputs(dest):
    dest.mkdir()
    sel = read(STAGE/'work/state/refine/selected.json')
    contracts = {c['id']:c for c in read(STAGE/'task/benchmark.json')['contracts']}
    libs = {'Library_'+digest(json.dumps(lib,sort_keys=True,ensure_ascii=False)):lib
            for item in sel.values() for lib in item.get('libraries',[])}
    def libkey(prefix):
        k, = [p for p in libs if p.startswith('Library_'+prefix)]
        return k
    def extract(p,n):
        if p in libs:
            assert libs[p]['arch']
            return block(libs[p]['aux'],n)
        assert contracts[p]['context']==['context begin interpretation Arch .']
        return block(sel[p]['aux'],n)

    meta, reference = {}, {}
    def add(label,target,name,p=None,m=None,prelude='',tag='',absent=False):
        target_code=extract(target,name)
        head, _ = split(target_code)
        source=extract(p,m) if p and not absent else ''
        prefix = prelude+source
        # A caller supplies one candidate and the minimal declarations needed
        # to replay it. Never pass the target's recorded proof to the selector.
        assert 'lemma '+name+':' not in prefix
        if source:
            s_head, template = split(source)
            same=s_head.split(':',1)[1].split()==head.split(':',1)[1].split()
            assumptions=re.findall(r'\b(?:assumes|and)\s+(\w+):',head)
            attrs='[OF '+' '.join(assumptions)+']' if same and assumptions else ''
            fact='by (fact '+m+attrs+')'
            rule='by (rule '+m+attrs+'; (assumption | simp))'
            if same:
                policy=[('fact',fact),('rule',rule),('simp','by simp')]
            elif tag=='field_edit':
                # A hand-specified ablation of the archived gamma/prio.py edit.
                changed=template.replace('tcb_time_slice','tcb_priority').replace('tcbTimeSlice','tcbPriority')
                repaired=changed.replace('inQ_def k split','inQ_def k nq split')
                assert repaired!=changed
                policy=[('rule',rule),('field',changed),('field_nq',repaired)]
            else:
                policy=[('rule',rule),('template',template),('simp','by simp')]
        else:
            policy=[('simp','by simp'),('auto','by auto'),('blast','by blast')]
        assert not FORBID.search(prefix+head+''.join(c for _,c in policy))
        assert label not in meta and re.fullmatch(r'\w+',label)
        meta[label]=dict(target=target,local=name,provider=p,source=m,tag=tag,
                         source_in_prefix=bool(source),statement=digest(head),prefix=digest(prefix),
                         plan=[k for k,_ in policy])
        reference[label]=target_code
        (dest/(label+'.prefix')).write_text(prefix)
        (dest/(label+'.head')).write_text(head+'\n')
        (dest/(label+'.actions')).write_text(' '.join(k for k,_ in policy))
        for action,body in policy:
            (dest/(label+'.'+action)).write_text(body.strip()+'\n')

    with (HERE.parent/'local-priority.csv').open() as stream:
        for row in csv.DictReader(stream):
            add(row['name'],row['target'],row['name'],row['source'],row['source_name'],tag='exact')
    add('pool','c0249','alpha_clear_pool','c0238','alpha_pool_update',tag='template')
    for t,n in [('c0055','alpha_eq_pt'),('c0079','delta_eq_pg')]:
        add(n,t,n,'c0198','main_eq_pd',extract('c0198','main_equiv'),tag='template')
    add('machine','c0190','gamma_machine',libkey('9e2cb'),'delta_do_machine_corres',tag='general')
    add('priority','c0166','gamma_priority_frame','c0223','gamma_slice_frame',
        libs[libkey('d10ee')]['aux']+'\n',tag='field_edit')
    add('collision','c0180','delta_bitmapQ','c0007','alpha_bitmap',tag='wrong_source')
    add('no_candidate','c0036','alpha_mach_ps',tag='local_fallback')
    add('absent','c0121','d121_prev_less','c0083','delta_prev_less',tag='unavailable',absent=True)
    (dest/'index').write_text('\n'.join(meta)+'\n')
    assert len(meta)==15
    return meta,reference

def evaluate(root,extended):
    samples=root/'inputs'
    meta,reference=inputs(samples)
    save(root/'cases.json',meta)
    if extended:
        (samples/'extended').touch()
    # Reuse the project's isolated runner and unmodified probe loader. Only
    # the observer following the loader is replaced with a budget controller.
    host=native.HERE
    try:
        native.HERE=HERE
        native.invoke(ASSETS,STAGE,samples,root/'run.log')
    finally:
        native.HERE=host
    loads={}
    events=[]
    decisions=[]
    for s in (root/'run.log').read_text(errors='replace').splitlines():
        if s.startswith('PM_BROKEN '):
            print('prefix or runtime error:',s)
        if s.startswith('PM_LOADED '):
            _,uid,duration=s.split()
            loads[uid]=int(duration)
        if s.startswith('PM_ACTION '):
            _,uid,mode,limit,action,code,cost,elapsed=s.split()
            events.append(dict(id=uid,arm=mode,limit_ms=int(limit),action=action,outcome=code,
                               action_us=int(cost),elapsed_us=int(elapsed)))
        if s.startswith('PM_RESULT '):
            _,uid,mode,limit,decision,elapsed=s.split()
            decisions.append(dict(id=uid,arm=mode,limit_ms=int(limit),decision=decision,
                                  prefix_us=loads[uid],elapsed_us=int(elapsed)))
            print(uid,mode,limit,decision,elapsed,flush=True)
    save(root/'events.json',events)
    save(root/'decisions.json',decisions)
    assert set(loads)==set(meta) and len(decisions)==(6*len(meta)+3 if extended else 4*len(meta))
    validate=root/'confirm'
    validate.mkdir()
    witness={}
    def add(uid,action,body):
        key=uid+'__'+action
        prefix=(samples/(uid+'.prefix')).read_text()
        text='1'+(prefix+chr(1) if prefix else '')+body
        assert not FORBID.search(text)
        witness[key]=digest(text)
        (validate/(key+'.input')).write_text(text)
    for uid in meta:
        add(uid,'reference',reference[uid])
    for r in decisions:
        uid,k=r['id'],r['decision']
        if k in ('deadline','open','deferred'):
            continue
        head=(samples/(uid+'.head')).read_text()
        body='by '+k+'\n' if r['arm']=='local' else (samples/(uid+'.'+k)).read_text()
        add(uid,k,head+body)
    (validate/'index').write_text('\n'.join(witness)+'\n')
    save(root/'fingerprints.json',witness)
    native.invoke(ASSETS,STAGE,validate,root/'confirm.log',validate=True)
    results={}
    for s in (root/'confirm.log').read_text(errors='replace').splitlines():
        if s.startswith('PM_VALIDATE '):
            _,key,code,duration=s.split()
            results[key]=dict(result=code,time_s=duration,input=witness[key])
    save(root/'confirmed.json',results)
    assert set(results)==set(witness)
    assert all(r["result"]=="theory" for r in results.values()), "Independent replay failed"
    print('confirmed',Counter(r['result'] for r in results.values()))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    parser.add_argument('--extended',action='store_true',help='Add split budgets and follow-up on three pilot timeouts')
    args=parser.parse_args()
    root=args.output.resolve()
    root.mkdir(parents=True)
    evaluate(root,args.extended)

