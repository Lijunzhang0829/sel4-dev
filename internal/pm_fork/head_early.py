"""Audit a fresh, uninterrupted run by elapsed time, verified transactions and token receipts."""
from collections import Counter
from pathlib import Path
import json
import sys

from .head_online_score import score, read
from .history import _events, _stamp, _fingerprint, NS
from .stage_head import differences, REFERENCE


def summarize(root):
    log=root/'log'
    conf=read(log/'start.json')
    start=_stamp(conf['started_at'])
    seconds=conf['budget_seconds']
    if differences(REFERENCE,root,seconds=seconds):
        raise ValueError('Different resource or harness contract')
    out=score(root)
    integrity=read(log/'integrity.json')
    out['integrity']={k:integrity.get(k) for k in
                      ('projection_ok','session_diff','unfinished','unknown_tail','peak_slots')}
    out['usage_complete']=read(log/'status.json')['usage'].get('usage_complete')
    if not out.get('matches_cutoff'):
        raise ValueError('Missing or invalid cutoff')
    proof=read(log/'cutoff/selected.json')
    commits={}
    requests={}
    withdrawn=set()
    submit={}
    seen=set()
    last={}
    visits=Counter()
    repeats=Counter()
    for e in _events(log/'timeline.jsonl'):
        t=(e['utc_ns']-start)/NS
        if not 0<=t<=seconds or e.get('scope','refine')!='refine':
            continue
        op=e['event_type']
        if op=='board_plan':
            import board
            workers=e['workers']
            owners=board.plan(read(root/'task/benchmark.json')['contracts'],workers,
                              read(root/'task/theory-plan.json')['theories'])
            if _fingerprint(owners)!=e['plan_hash']:
                raise ValueError('Cannot reproduce initial assignment')
            out['initial_by_position']=_fingerprint({k:workers.index(v) for k,v in owners.items()})
            out['agent_count_initial']=len(workers)
        if op=='job_submitted':
            for k in e['target_ids']:
                submit.setdefault(k,t)
        if op in ('board_need','board_unneed'):
            for k in e['ids']:
                pair=k,e['provider']
                if op=='board_need':
                    requests.setdefault(pair,t)
                else:
                    withdrawn.add(pair)
        if op=='selection_committed':
            if e['removed'] or e['replaced']:
                raise ValueError('Non-monotone selection requires per-version scoring')
            commits.update(dict.fromkeys(e['added'],t))
        if op=='planning_recommendation':
            for w,k,x in e['recommendations']:
                if w!=e.get('agent_id'):
                    continue
                if w in last:
                    repeats['pairs']+=1
                    repeats['complete']+=k==last[w][0]
                    repeats['explore']+=x is not None and x==last[w][1]
                last[w]=k,x
                info=e.get('plan_info',{}).get(k,{})
                visits['personal']+=1
                visits['has_metadata']+=bool(info)
                visits['last_need']+=bool(info.get('last_need'))
                visits['cooling']+=bool(info.get('cooling'))
    if commits.keys()!=proof.keys():
        raise ValueError('Selection mismatch')
    valid={(k,v):t for (k,v),t in requests.items() if (k,v) not in withdrawn
           and t<min(commits.get(k,seconds),commits.get(v,seconds))}
    out['needs']=dict(unique=len(requests),withdrawn=len(withdrawn),open_when_requested=len(valid),
        provider_selected=sum(v in commits for k,v in valid),
        consumer_selected=sum(k in commits for k,v in valid),
        prior_import=sum(k in proof and v in proof[k]['imports'] and commits[v]<commits[k] for k,v in valid))
    tokens=[]
    resources=[]
    missing=0
    for e in _events(log/'metrics/events.jsonl'):
        t=e['timestamp']-start/NS
        if not 0<=t<=seconds:
            continue
        if e['kind']=='response_usage' and e['event_id'] not in seen:
            seen.add(e['event_id'])
            if e.get('usage_status')=='reported':
                tokens.append((t,e['usage']))
            else:
                missing+=1
        if e['kind']=='resources':
            cg=e['cgroup']
            cpu=int(cg['cpu.stat'].split()[1])/1e6
            resources.append((t,cpu,int(cg['memory.peak']),cg['memory.events']))
    if len(resources)>1:
        f,l=resources[0],resources[-1]
        out['resources']=dict(samples=len(resources),peak_GiB=round(max(r[2] for r in resources)/2**30,2),
                              mean_cores=round((l[1]-f[1])/(l[0]-f[0]),2),events=l[3])
    out.update(views=visits,repeats=repeats,windows=[],unreported=missing)
    for cutoff in sorted(set(range(300,seconds+1,300))|{seconds}):
        selected={k for k,t in commits.items() if t<=cutoff}
        earlier={(k,v) for k in selected for v in proof[k]['imports'] if commits[v]<commits[k]}
        simultaneous={(k,v) for k in selected for v in proof[k]['imports'] if commits[v]==commits[k]}
        if any(commits[v]>commits[k] for k in selected for v in proof[k]['imports']):
            raise ValueError('Future import')
        usage=Counter()
        for t,receipt in tokens:
            if t<=cutoff:
                usage.update(receipt)
        uncached=usage['input_tokens']-usage['cached_input_tokens']
        output=usage['output_tokens']
        out['windows'].append(dict(seconds=cutoff,accepted=len(selected),
            mean_selected=round(sum(cutoff-commits[k] for k in selected)/cutoff,2),
            prior_consumers=len({k for k,v in earlier}),prior_providers=len({v for k,v in earlier}),
            prior_edges=len(earlier),same_tx_edges=len(simultaneous),
            import_before_first_submit=sum(commits[v]<submit.get(k,0) for k,v in earlier),
            total=usage['total_tokens'],cached=usage['cached_input_tokens'],uncached=uncached,output=output,
            uncached_per_goal=round(uncached/len(selected)) if selected else None,
            output_per_goal=round(output/len(selected)) if selected else None))
    out['token_total_matches']=out['windows'][-1]['total']==out['tokens']['total_tokens']
    return out


if __name__=='__main__':
    print(json.dumps([summarize(Path(arg)) for arg in sys.argv[1:]],indent=2))
