"""Offline 2x2 replay. Historical proof imports are used only for evaluation."""
import argparse
from collections import Counter, defaultdict
from pathlib import Path
import json

from .head_rotation import replay, read, _events, NS, _stamp
from .head_ablation import RUNS

BASE = (2,4,'requested')
ARMS = {BASE:'feedback', (*BASE,None,0,True,False):'demand',
        (*BASE,'spaced5',3,False,True):'response', (*BASE,'spaced5',3,True,True):'both',
        (*BASE,'spaced5',3,True,True,False):'no_static_tie'}


def audit(root, proxy=None):
    proofs = []
    benchmark = read(root/'task/benchmark.json')['contracts']
    for name in RUNS[:3]:
        ref = Path('reports')/name
        assert read(ref/'task/benchmark.json')['contracts'] == benchmark
        proofs.append({k:set(v['imports']) for k,v in read(ref/'work/state/refine/selected.json').items()})
    records = defaultdict(list)
    def collect(p,w,t,pair,selected):
        records[p].append((w,t,pair,selected))
    result = replay(root, ARMS, proxy_task=proxy, audit=collect)
    start = read(root/'log/start.json')
    begin = _stamp(start['started_at'])
    end = min(begin+1800*NS,_stamp(start['deadline_at']))
    pending, accepted = {},{}
    actions = {}
    events = root/'log/timeline.jsonl'
    for e in _events(events if events.exists() else root/'work/state/timeline.jsonl'):
        t = e['utc_ns']
        if t>end+NS:
            break
        if not begin<=t<=end or e.get('scope','refine')!='refine':
            continue
        kind,w = e['event_type'],e.get('agent_id')
        if kind=='selection_committed':
            for k in e['removed']:
                accepted.pop(k,None)
            accepted.update(dict.fromkeys(e['versions'],t))
        elif ((proxy and kind=='board_view' and e.get('view') in ('tasks','brief'))
              or (not proxy and kind=='planning_recommendation' and any(a==w for a,*_ in e['recommendations']))):
            pending[w]=t
        elif kind in ('probe_queued','job_submitted') and w in pending:
            work = set(e['target_ids']) if kind=='job_submitted' else {e.get('logical_target')}-{None}
            if work:
                viewed=pending.pop(w)
                if viewed<=t<=viewed+120*NS:
                    actions[w,viewed]=work
    out=dict(unmatched=result['unmatched'])
    no_static={(w,t):pair[0] for w,t,pair,s in records[(*BASE,'spaced5',3,True,True,False)]}
    response_only={(w,t):pair[0] for w,t,pair,s in records[(*BASE,'spaced5',3,False,True)]}
    for p,label in ARMS.items():
        count=Counter()
        for w,t,(k,x),s in records[p]:
            if label=='both':
                count['changed_vs_no_static']+=k!=no_static[w,t]
            if label in ('both','no_static_tie'):
                count['changed_vs_response']+=k!=response_only[w,t]
            if (w,t) not in actions:
                continue
            count['decisions']+=1
            count['next_complete']+=k in actions[w,t]
            count['next_explore']+=x in actions[w,t]
            if t+300*NS<=end:
                count['full_windows']+=1
                for target,queue in ((k,'complete'),(x,'explore')):
                    count[queue+'_300']+=t<accepted.get(target,0)<=t+300*NS
            ready=[d[k]<=s for d in proofs]
            count['ready']+=sum(ready)>=2
            count['unlock']+=sum(ok and any(c not in s and dep-s=={k} for c,dep in d.items())
                                 for d,ok in zip(proofs,ready))>=2
        info=result[str(p)]
        out[label]=dict(count,views=info['views'],complete_repeat=info['complete']['repeat'],
                        explore_repeat=info['explore']['repeat'])
    return out


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path)
    parser.add_argument('--proxy',type=Path)
    a=parser.parse_args()
    print(json.dumps(audit(a.root,a.proxy),indent=2))
