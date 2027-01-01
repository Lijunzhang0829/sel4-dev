"""Paired pre-action audit of opening work sets. Historical actions stay fixed."""
from collections import Counter,defaultdict
from pathlib import Path
import sys,json
from .head_rotation import replay,read,_events,_stamp,NS
from .head_p0 import BASE

OPEN=(*BASE,'spaced5',3,True,True,False,True)


def compare(root):
    snapshots=defaultdict(dict)
    def record(policy,w,t,ranked,busy):
        if policy not in (BASE,OPEN):
            return
        available=[r for r in ranked if r['id'] not in busy]
        batch=([r['id'] for r in available[:4]] if policy==BASE else available[0]['plan_info']['batch'])
        snapshots[w,t][policy]=batch

    results=replay(root,[BASE,OPEN],slate=record)
    log=root/'log'
    conf=read(log/'start.json')
    begin,end=map(_stamp,(conf['started_at'],conf['deadline_at']))
    last,accepted,actions={},{},{}
    for e in _events(log/'timeline.jsonl'):
        t=e['utc_ns']
        if not begin<=t<=end or e.get('scope','refine')!='refine':
            continue
        w,op=e.get('agent_id'),e['event_type']
        if op=='planning_recommendation' and any(a==w for a,*_ in e['recommendations']):
            last[w]=t
        if op=='selection_committed':
            if e['removed'] or e['replaced']:
                raise ValueError('Expected monotone selection')
            accepted.update(dict.fromkeys(e['added'],t))
        if op in ('job_submitted','probe_queued') and w in last:
            work=set(e['target_ids']) if op=='job_submitted' else {e.get('logical_target')}-{None}
            if work:
                view=last.pop(w)
                if view<=t<=view+120*NS and (w,view) in snapshots:
                    actions[w,view]=work
    proof=read(log/'cutoff/selected.json')
    if set(accepted)!=set(proof):
        raise ValueError('Different cutoff')
    reused={v for c in proof for v in proof[c]['imports'] if accepted[v]<accepted[c]}
    out=dict(run=root.name,unmatched=results['unmatched'])
    for label,policy in [('base',BASE),('opening',OPEN)]:
        values=Counter()
        for key,act in actions.items():
            w,t=key
            batch=snapshots[key][policy]
            values['decisions']+=1
            values['next_in_batch']+=bool(act.intersection(batch))
            values['next_first']+=bool(batch and batch[0] in act)
            if t+300*NS<=end:
                values['windows']+=1
                values['items']+=len(batch)
                hit=[k for k in batch if t<accepted.get(k,0)<=t+300*NS]
                values['accepted_300']+=len(hit)
                values['first_300']+=bool(batch and batch[0] in hit)
                values['later_imported_300']+=sum(k in reused for k in hit)
        out[label]=values
    return out


if __name__=='__main__':
    print(json.dumps([compare(Path(a)) for a in sys.argv[1:]],indent=2))
