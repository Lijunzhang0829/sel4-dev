"""Run from repo root with python3 docs/pm-v5/scheduling/analyze.py."""
import json,csv,re,statistics as st
from pathlib import Path
from collections import Counter,defaultdict
from datetime import datetime
root=Path('reports/paired-v5-20261220-001')
out=Path(__file__).parent
def read(p):return json.loads(p.read_bytes())
def save(name,rows):
    with (out/(name+'.csv')).open('w') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
def med(a):return round(st.median(a),2) if a else None
def stats(a):return dict(n=len(a),median=med(a),total=round(sum(a),2),positive=sum(x>0 for x in a))
providers=[];details=[];needs=[];summary={};runs={};allprobes={};regular={}
def analyze(arm):
 allprobes[arm]=defaultdict(list);regular[arm]=defaultdict(list)
 d=root/arm; w=d/'work'; r=w/'state/refine'
 result=read(d/'log/result.json');start=datetime.fromisoformat(result['started_at']).timestamp()
 sel=read(r/'selected.json');spec=read(d/'task/benchmark.json')['contracts']
 names={row['id']:row['name'] for row in spec}
 edges={(k,p) for k,v in sel.items() for p in v['imports']}
 fan=Counter(p for k,p in edges)
 ev=sorted(map(json.loads,open(d/'log/timeline.jsonl')),key=lambda e:e['utc_ns'])
 accepted={};rank={};probes=defaultdict(list);declare={};signal={};batch=set();types=Counter()
 for e in ev:
    t=round(e['utc_ns']/1e9-start,4);kind=e['event_type']
    if t<0 or t>result['budget_seconds']:continue
    if kind=='selection_committed':
        assert not e['removed'] and not e['replaced']
        pos=len(accepted)+(1+len(e['added']))/2
        for k in e['added']:accepted[k]=t;rank[k]=pos
    if kind=='job_submitted':
        j=read(r/'jobs'/(e['job_id']+'.json'))['inputs']
        for k,v in j.items():
            for p in v['imports']:
                if p in j:batch.add((k,p))
                signal.setdefault((k,p),(t,'submit'))
    if kind=='board_need':
        declare.setdefault((e['target_ids'][0],e['provider']),t)
    if kind=='helper_decision' and e['choice']=='import':
        signal.setdefault((e['target_ids'][0],e['provider']),(t,'decision'))
    if kind!='probe_queued':continue
    k,=e['target_ids']
    allprobes[arm][k].append((t,e['request_hash']))
    if not e['raw']:regular[arm][k].append((t,e['request_hash']))
    path=(w/e['diagnostic']).parent/'input'
    assert path.exists()
    body=path.read_text()[len(e['probe_id'])+2:].split(chr(1))[-1] if path.exists() else ''
    if e['raw'] and not re.search(r'\b(?:lemma|theorem|corollary)\s+'+re.escape(names[k])+r'(?=[:\s\[])',body):
        types['excluded_raw']+=1;continue
    types['named_raw' if e['raw'] else 'regular']+=1
    probes[k].append((t,e['request_hash']))
    for c,p in edges:
        if c==k and re.search(r"(?<![\w'])"+re.escape(names[p])+r"(?![\w'])",body):
            signal.setdefault((k,p),(t,'mention'))
 assert set(accepted)==set(sel) and len(sel)==result['selected_targets']
 runs[arm]=(edges,fan,accepted,rank,probes)
 for k in sorted(sel):
    providers.append(dict(arm=arm,id=k,name=names[k],consumers=fan[k],seconds=accepted[k],rank=rank[k]))
 for (k,p),t in declare.items():
    end=accepted.get(p,7200)
    needs.append(dict(arm=arm,consumer=k,provider=p,need_s=t,provider_s=accepted.get(p),wait_s=round(max(0,end-t),2),final_import=int((k,p) in edges),further_probes=sum(t<x<end for x,h in probes[k])))
 for k,p in sorted(edges):
    end=accepted[p];assert accepted[k]>=end
    t,src=signal.get((k,p),(None,'missing'))
    first=probes[k][0][0] if probes[k] else None
    details.append(dict(arm=arm,consumer=k,provider=p,provider_s=end,consumer_s=accepted[k],same_commit=int(end==accepted[k]),ever_batched=int((k,p) in batch),first_signal_s=t,source=src,signal_gap_s=None if t is None else round(max(0,end-t),2),first_probe_s=first,probe_gap_s=None if first is None else round(max(0,end-first),2),probes_before=sum(x<end for x,h in probes[k])))
 rows=[x for x in details if x['arm']==arm]
 a=summary[arm]=dict(selected=len(sel),edges=len(edges),types=types,same_commit=sum(x['same_commit'] for x in rows),resident=sum(e['event_type']=='resident_started' for e in ev))
 for tag,pred in [('many',lambda n:n>=3),('few',lambda n:0<n<3),('none',lambda n:n==0)]:
    ids=[k for k in sel if pred(fan[k])]
    a[tag]=dict(n=len(ids),rank=med([rank[k] for k in ids]),seconds=med([accepted[k] for k in ids]))
 for field in ['signal_gap_s','probe_gap_s']:
    a[field]=stats([x[field] for x in rows if x[field]!=None])
    a[field]['positive_only']=stats([x[field] for x in rows if x[field] and x[field]>0])
 a['positive_signals']=Counter(x['source'] for x in rows if x['signal_gap_s'] and x['signal_gap_s']>0)
for arm in ['codex','proofmason']:analyze(arm)
ce,cf,ct,cr,cp=runs['codex'];pe,pf,pt,pr,pp=runs['proofmason']
assert read(root/'codex/task/initial-plan.json')==read(root/'proofmason/task/initial-plan.json')
summary['common']={'selected':len(ct.keys()&pt.keys()),'edges':len(ce&pe)}
for n in [2,3,4,5]:
 ids=[k for k in cf if min(cf[k],pf[k])>=n]
 summary['common'][n]=dict(n=len(ids),codex_s=med([ct[k] for k in ids]),pm_s=med([pt[k] for k in ids]),pm_first=sum(pt[k]<ct[k] for k in ids),pm_gain_s=med([ct[k]-pt[k] for k in ids]),codex_rank=med([cr[k] for k in ids]),pm_rank=med([pr[k] for k in ids]))
summary['needs']=stats([x['wait_s'] for x in needs])
cons=[]
for arm,(edges,fan,t,rank,probes) in runs.items():
 for label,es in [('all',edges),('shared',ce&pe),('separate',{(k,p) for k,p in ce&pe if ct[k]!=ct[p] and pt[k]!=pt[p]})]:
    pairs=[(k,p) for k,p in sorted(es) if probes[k] and (label=='all' or (cp[k] and pp[k]))]
    gaps=[round(max(0,t[p]-probes[k][0][0]),2) for k,p in pairs]
    rows=[]
    for k in sorted({k for k,p in pairs}):
        end=max(t[p] for c,p in pairs if c==k)
        seq=[h for x,h in probes[k] if x<end]
        rows.append(dict(arm=arm,scope=label,consumer=k,last_provider_s=end,first_probe_s=probes[k][0][0],before=len(seq),extra=max(0,len(seq)-1),exact_repeats=len(seq)-len(set(seq))))
    cons.extend(rows)
    summary[arm][label]=dict(pairs=stats(gaps),gap_positive_s=med([v for v in gaps if v]),consumers=len(rows),exposed=sum(x['before']>0 for x in rows),extra=stats([x['extra'] for x in rows]),exact=sum(x['exact_repeats'] for x in rows))
for f,rows in [('providers',providers),('edges',details),('needs',needs),('consumers',cons)]:save(f,rows)
(out/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
def paired(ids):
 def ranks(t):
    counts=Counter(t[k] for k in ct.keys()&pt.keys())
    return {k:sum(v for tm,v in counts.items() if tm<t[k])+(counts[t[k]]+1)/2 for k in ids}
 c,p=ranks(ct),ranks(pt)
 return dict(n=len(ids),pm_earlier=stats([ct[k]-pt[k] for k in ids]),raw_gain=stats([cr[k]-pr[k] for k in ids]),common_gain=stats([c[k]-p[k] for k in ids]),common_tied=sum(c[k]==p[k] for k in ids))
high={k for k in cf if min(cf[k],pf[k])>=3}
summary['priority']={'high':paired(high),'others':paired((ct.keys()&pt.keys())-high)}
summary['sensitivity']={}
base={(k,p) for k,p in ce&pe if cp[k] and pp[k]}
for label,logs in [('regular',regular),('all_contexts',allprobes)]:
 pairs=[(k,p) for k,p in base if logs['codex'][k] and logs['proofmason'][k]]
 for arm,ts in [('codex',ct),('proofmason',pt)]:
    log=logs[arm]
    gaps=[ts[p]-log[k][0][0] for k,p in pairs if ts[p]>log[k][0][0]]
    extra=[max(0,sum(x<max(ts[p] for c,p in pairs if c==k) for x,h in log[k])-1) for k in {c for c,p in pairs}]
    summary['sensitivity'][arm+'_'+label]=dict(pairs=len(pairs),positive_gap=stats(gaps),extra=stats(extra))
(out/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
print(summary['priority'],summary['sensitivity'])
for arm,t,logs in [('codex',ct,cp),('proofmason',pt,pp)]:
    keys={k for k,p in base}
    valid={k:[x for x,h in logs[k] if x<t[k]] for k in keys}
    summary[arm]['shared']['probes_pre_accept']=sum(map(len,valid.values()))
    summary[arm]['shared']['pre_accept_consumers']=sum(bool(a) for a in valid.values())
    print(arm,summary[arm]['shared'])
(out/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
