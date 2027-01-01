"""Change only the ordering at actual user-visible decisions and check replay fidelity.

Run with PYTHONPATH=regen/v5/work to use the trusted board planner.
"""
from collections import Counter, defaultdict
from pathlib import Path
import sys
import json

import board
from .head_ablation import recommendations, read
from .history import _events, _fingerprint, _stamp, NS


def compare(run, decisions=None):
    spec = read(run/'task/benchmark.json')
    graph = read(run/'task/head-order.json')
    actual = graph['policy']
    alternative = 'E' if actual=='E_late_local' else 'E_late_local'
    groups = {k:g['name'] for g in read(run/'task/theory-plan.json')['theories'] for k in g['contract_ids']}
    start = read(run/'log/start.json')
    begin,deadline = (_stamp(start[k]) for k in ('started_at','deadline_at'))
    jobs, selected, owners, pending = {}, {}, {}, {}
    needs = defaultdict(set)
    drafts,tried = set(),set()
    errors,stats = Counter(),Counter()
    variants = set()
    path = run/'log/timeline.jsonl'
    for e in _events(path if path.exists() else run/'work/state/timeline.jsonl'):
        if not begin<=e['utc_ns']<=deadline or e.get('scope','refine')!='refine':
            continue
        op,agent = e['event_type'],e.get('agent_id')
        if op=='board_plan':
            owners = board.plan(spec['contracts'],e['workers'],read(run/'task/theory-plan.json')['theories'])
            if _fingerprint(owners)!=e['plan_hash']:
                raise ValueError('Initial assignment mismatch')
        elif op=='board_assign':
            owners.update(dict.fromkeys(e['ids'],e['worker']))
        elif op in ('board_retire','board_regroup'):
            raise ValueError('Unsupported ownership or grouping change')
        elif op=='board_share':
            drafts.update(e['ids'])
        elif op in ('board_need','board_unneed'):
            for k in e['ids']:
                (needs[k].add if op=='board_need' else needs[k].discard)(e['provider'])
        elif op=='selection_committed':
            for k in e['removed']:
                selected.pop(k)
            selected.update(e['versions'])
            for k,deps in needs.items():
                if deps & e['versions'].keys():
                    errors[k] = 0
        elif op=='job_submitted':
            jobs[e['job_id']] = e['target_ids']
            drafts.update(e['target_ids'])
            tried.update(e['target_ids'])
        elif op=='job_finished':
            jobs.pop(e['job_id'],None)
        elif op=='probe_started' and e.get('logical_target'):
            tried.add(e['logical_target'])
        elif op=='probe_finished' and e.get('logical_target') and e['status'] in ('partial','finished','error'):
            k = e['logical_target']
            errors[k] = errors[k]+1 if e['status']=='error' else 0
        elif op=='planning_recommendation':
            busy = set().union(*jobs.values())
            args = (owners,groups,graph,set(selected),busy,needs,drafts,errors,tried)
            current = recommendations(actual,*args)
            other = recommendations(alternative,*args)
            for w,a,b in e['recommendations']:
                if w!=agent:
                    continue
                pending.pop(w,None)
                stats['self_views'] += 1
                if decisions is not None:
                    decisions.append((w,a,current.get(w)==(a,b),other.get(w,(None,None))[0]))
                if current.get(w)!=(a,b):
                    stats['mismatch'] += 1
                    continue
                stats['matched'] += 1
                if other[w][0]!=a:
                    stats['changed_top'] += 1
                    variants.add((w,a,other[w][0]))
                    stats.setdefault('first_change_s',round((e['utc_ns']-begin)/NS,1))
                    pending[w] = a,other[w][0]
                if other[w][1]!=b:
                    stats['changed_explore'] += 1
        if op in ('probe_queued','job_submitted') and agent in pending:
            ids = set(e['target_ids']) if op=='job_submitted' else {e.get('logical_target')}-{None}
            if ids:
                a,b = pending.pop(agent)
                key = 'both' if {a,b}<=ids else 'shown' if a in ids else 'alternative' if b in ids else 'neither'
                stats['next_'+key] += 1
    return dict(stats,unique_swaps=len(variants))


if __name__=='__main__':
    for arg in sys.argv[1:]:
        print(json.dumps(compare(Path(arg)),indent=2))
