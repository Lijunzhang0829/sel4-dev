"""Closed-loop recommendation replay on fixed historical actions. No online calls."""
from collections import Counter, defaultdict
import json
from pathlib import Path

import board
from head_order import observe, order
from .head_ablation import read
from .history import NS, _events, _fingerprint, _stamp


def replay(root, variants, *, proxy_task=None, audit=None, slate=None):
    task = root/'task'
    contracts = read(task/'benchmark.json')['contracts']
    if proxy_task:
        if contracts != read(proxy_task/'benchmark.json')['contracts']:
            raise ValueError('Different contracts')
        task = proxy_task
    theories = read(task/'theory-plan.json')['theories']
    groups = {k:g['name'] for g in theories for k in g['contract_ids']}
    graph = read(task/'head-order.json')
    graph['statement_lengths'] = {c['id']:len(c['statement']) for c in contracts}
    start = read(root/'log/start.json')
    begin, end = map(_stamp, (start['started_at'],start['deadline_at']))
    if proxy_task:
        end = min(end,begin+1800*NS)
    owners, selected, jobs = {}, {}, {}
    needs, errors = defaultdict(set),Counter()
    drafts, tried, actions = set(),set(),defaultdict(list)
    actual = (2,4,'requested') if graph.get('rotate')=='requested' else 0
    if graph.get('exploration'):
        actual = (*actual,graph['exploration'],graph['explore_after'])
    if graph.get('respond') or graph.get('demand'):
        actual = (*actual[:3], graph.get('exploration'), graph.get('explore_after',0),
                  bool(graph.get('demand')), bool(graph.get('respond')))
        if not graph.get('static_tie',True):
            actual = (*actual,False)
        if graph.get('opening'):
            actual = (*actual,True)
    def after(p):
        return p[4] if p and len(p)>3 else 0
    variants = list(dict.fromkeys([actual,*variants]))
    states = {p:{} for p in variants}
    views = {p:[] for p in variants}
    missed = 0
    timeline = root/'log/timeline.jsonl'
    for e in _events(timeline if timeline.exists() else root/'work/state/timeline.jsonl'):
        if proxy_task and e['utc_ns']>end+NS:
            break
        if not begin<=e['utc_ns']<=end or e.get('scope','refine')!='refine':
            continue
        op,w,k = e['event_type'],e.get('agent_id'),e.get('logical_target')
        if proxy_task and op=='board_view' and e.get('view') in ('tasks','brief') and w in owners.values():
            op = 'planning_recommendation'
            e = dict(e,event_type=op,recommendations=[[w,None,None]])
        if op=='planning_recommendation':
            for worker,a,b in e['recommendations']:
                if worker!=w:
                    continue
                live = owners.keys()-selected.keys()
                busy = set().union(*jobs.values())
                req = defaultdict(list)
                for key in live:
                    for v in needs[key]:
                        req[v].append(key)
                rows = [dict(id=v,owner=w,waiting=needs[v]-selected.keys(),
                             ready=needs[v]&selected.keys(),requested_by=req[v])
                        for v in live if owners[v]==w]
                if proxy_task and not any(r['id'] not in busy for r in rows):
                    continue
                for p,state in states.items():
                    hist = dict(state,errors=errors,tried=tried)
                    data = dict(owners=owners,theory_of=groups,drafts=drafts,needs=needs)
                    settings = dict(graph,
                                    opening=bool(p and len(p)>8 and p[8]),
                                    demand=bool(p and len(p)>5 and p[5]),
                                    respond=bool(p and len(p)>6 and p[6]),
                                    static_tie=p[7] if p and len(p)>7 else True,
                                    exploration=p[3] if after(p) else None,
                                    rotate=p[2] if p and len(p)>2 else bool(p))
                    ranked = order([r.copy() for r in rows],data,selected,busy,settings,hist)
                    best = next((r for r in ranked if r.get('priority')),None)
                    if not best:
                        raise ValueError('No open work at recommendation')
                    pair = (best['id'],best.get('explore'))
                    if not proxy_task and p==actual and pair!=(a,b):
                        if p:
                            observe(state,e,explore_after=after(p))
                        missed += 1
                        break
                    if slate is not None:
                        slate(p,w,e['utc_ns'],ranked,busy)
                    if audit is not None:
                        audit(p, w, e['utc_ns'], pair, set(selected))
                    views[p].append((w,e['utc_ns'],pair,bool(best['requested_by']),bool(best['waiting'])))
                    if p:
                        observe(state,dict(e,recommendations=[[w,*pair]]),*p[:2],completion_only=len(p)>2,explore_after=after(p))
            continue
        if op=='board_plan':
            owners = board.plan(contracts,e['workers'],None if proxy_task else theories)
            if _fingerprint(owners)!=e['plan_hash']:
                raise ValueError('Changed planner')
        elif op=='board_assign':
            owners.update(dict.fromkeys(e['ids'],e['worker']))
        elif op in ('board_retire','board_regroup'):
            raise ValueError('Unsupported transfer')
        elif op=='board_share':
            drafts.update(e['ids'])
        elif op in ('board_need','board_unneed'):
            for v in e['ids']:
                (needs[v].add if op=='board_need' else needs[v].discard)(e['provider'])
        elif op=='selection_committed':
            for v in e['removed']:
                del selected[v]
            selected.update(e['versions'])
            for v,deps in needs.items():
                if deps & e['versions'].keys():
                    errors[v]=0
        elif op=='job_submitted':
            jobs[e['job_id']]=e['target_ids']
            drafts.update(e['target_ids'])
            tried.update(e['target_ids'])
        elif op=='job_finished':
            jobs.pop(e['job_id'],None)
        elif op=='probe_started' and k:
            tried.add(k)
        elif op=='probe_finished' and k and e['status'] in ('partial','finished','error'):
            errors[k] = errors[k]+1 if e['status']=='error' else 0
        if op in ('probe_queued','job_submitted'):
            ids = {k}-{None} if op=='probe_queued' else set(e['target_ids'])
            if ids:
                actions[w].append((e['utc_ns'],ids))
        for p,state in states.items():
            if p:
                state['needs']=needs
                observe(state,e,*p[:2],completion_only=len(p)>2,explore_after=after(p))
    hard = set(read(Path('docs/pm-v5/reuse-audit/historical_groups.json'))['groups']['both'])
    result = dict(unmatched=missed)
    attempted = {v for timeline in actions.values() for t,ids in timeline for v in ids}
    for p,events in views.items():
        metrics = dict(views=len(events),requested=sum(e[3] for e in events),
                       waiting=sum(e[4] for e in events))
        for i,label in enumerate(['complete','explore']):
            last = {}
            counts, strand = Counter(), Counter()
            for w,t,pair,_,_ in events:
                k = pair[i]
                counts[w,k]+=1
                strand['repeat'] += last.get(w)==k
                last[w]=k
                strand['unattempted'] += k not in attempted
                strand['action_120s'] += any(k in ids for at,ids in actions[w] if t<at<=t+120*NS)
            goals = {k for _,k in counts if k}
            metrics[label]=dict(strand,pairs=len(counts),peak=max(counts.values(),default=0),
                                unique=len(goals),hard=sorted(goals & hard), acted_goals=len(goals & attempted),
                                hard_views=sum(n for (_,k),n in counts.items() if k in hard))
        metrics['completion_changes'] = sum(a[2][0]!=b[2][0] for a,b in zip(events,views[actual],strict=True))
        result[str(p)] = metrics
    if actual and 0 in views:
        swaps = Counter()
        for observed,base in zip(views[actual],views[0],strict=True):
            if observed[:2]!=base[:2]:
                raise ValueError('Unpaired recommendation')
            if observed[2][0]!=base[2][0]:
                swaps[observed[0],base[2][0],observed[2][0]] += 1
        result['changes'] = [dict(role=w,original=a,shown=b,count=n)
                             for (w,a,b),n in swaps.most_common()]
    return result


if __name__=='__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run',type=Path)
    parser.add_argument('--proxy',type=Path,help='Replay historical board views under the same contracts')
    parser.add_argument('--output',type=Path)
    args = parser.parse_args()
    base = (2,4,'requested')
    results = replay(args.run,[base]+[(*base,kind,t) for kind in ('rotate','mixed','early','spaced3','spaced4','spaced5','spaced6') for t in (1,2,3)])
    if args.proxy:
        results['proxy'] = replay(args.proxy,[base,(*base,'spaced5',3),(*base,'early',3)],proxy_task=args.run/'task')
    if args.output:
        args.output.write_text(json.dumps(results,indent=2)+'\n')
    for k,v in results.items():
        if k=='proxy':
            print(k,v)
        elif isinstance(v,dict):
            print(k,v['views'],v['completion_changes'],v['explore'])
        else:
            print(k,v)
