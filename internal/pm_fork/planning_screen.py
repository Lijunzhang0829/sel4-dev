"""Offline ranking screen. No proof text, durations or final graph enter ranking."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from .history import _Clock, _apply, _events, _fingerprint, NS
from regen.v5.theory_plan import plan, terms
from regen.v5.work.theory_graph import dependencies


def read(path):
    return json.loads(path.read_bytes())


def rankings(bench, groups, chosen, busy, needs, seen):
    # Approximate the global tasks() key, without predicting who will take the task.
    todo = groups.keys() - chosen
    eligible = todo - busy
    requests = Counter(p for k in todo for p in needs.get(k, ()))
    def old(k):
        return -requests[k], -len(needs.get(k, set()) & chosen), k

    def ready(k):
        return bool(needs.get(k, set()) - chosen), *old(k)

    features = {r['id']: terms(r['statement']+' '+r['name']) for r in bench['contracts']}
    freq = Counter(w for words in features.values() for w in words)
    def breadth(k):
        # Count other active groups linked by non-ubiquitous terms.
        words = {w for w in features[k] if 2 <= freq[w] <= 12}
        return len({groups[j] for j in todo if groups[j]!=groups[k] and words & features[j]})

    untouched = eligible - seen
    return dict(tasks=sorted(eligible,key=old), ready=sorted(eligible,key=ready),
                fresh=sorted(untouched,key=old),
                breadth=sorted(untouched,key=lambda k:(-breadth(k), *old(k))))


def replay(root, width, times, policy=None, on_change=None):
    bench = read(root/'task/benchmark.json')
    proposal = plan(bench)
    groups = {k:g['name'] for g in proposal['theories'] for k in g['contract_ids']}
    pool = {k for g in proposal['theories'] if len(g['contract_ids'])==1 for k in g['contract_ids']}
    log = root/'log'
    status = read(log/'status.json')
    resume = log/'resume.json'
    clock = _Clock(status, read(resume) if resume.exists() else {})
    state = root/'work/state'
    if not times or min(times)<0 or max(times)>clock.duration or list(times)!=sorted(times):
        raise ValueError("Use increasing active times within the recorded run")
    events = []
    for e in _events(log/'timeline.jsonl'):
        if e['campaign_id'] != status['run_id']:
            raise ValueError("Foreign campaign event")
        t = clock.elapsed(e['utc_ns'])
        if t is None or e.get('scope','refine')!='refine':
            continue
        op = e['event_type']
        if op in ('native_finished','selection_committed','job_submitted','job_finished','probe_started'):
            events.append((t,op,e))
    for e in read(state/'refine/board.json')['events']:
        t = clock.elapsed(round(e['time']*NS))
        if t is not None and e['action'] in ('need','unneed'):
            events.append((t,e['action'],e))
    events.sort(key=lambda x:x[0])
    idx = 0
    chosen, jobs, checks, transactions = {}, {}, {}, {}
    seen = set()
    attempted = set()
    needs = defaultdict(set)
    digest = _fingerprint({})
    windows = []
    for second in times:
        while idx < len(events) and events[idx][0] <= second*NS:
            _, op, e = events[idx]
            idx += 1
            if op=='native_finished' and e['operation'] in ('check','check-batch') and e['status'] in ('passed','partial'):
                ids = e['target_ids'] if e['status']=='passed' else e['verified']
                checks[e['native_run_id']] = e['utc_ns'],set(ids)
            elif op=='selection_committed':
                tx = e['tx_id']
                if transactions.get(tx)==e['after']:
                    continue
                if tx in transactions or e['selection_seq']!=len(transactions)+1:
                    raise ValueError('Invalid selection sequence')
                _apply(state,e,chosen,digest,checks)
                transactions[tx] = digest = e['after']
            elif op=='job_submitted':
                jobs[e['job_id']] = e['target_ids']
                attempted.update(e["target_ids"])
                seen.update(e['target_ids'])
            elif op=='job_finished':
                jobs.pop(e['job_id'],None)
            elif op=='probe_started':
                seen.update(e['target_ids'])
            elif op in ('need','unneed'):
                for key in e['ids']:
                    (needs[key].add if op=='need' else needs[key].discard)(e['provider'])
            if on_change and op in ("selection_committed","need","unneed"):
                on_change(chosen,needs,op)
        busy = set().union(*jobs.values())
        order = rankings(bench,groups,set(chosen),busy,needs,seen)
        if policy:
            order.update(policy(bench,set(chosen),busy,needs,attempted,len(jobs),dependencies(chosen,{})))
        windows.append((second,{k:_fingerprint(v) for k,v in chosen.items()},{k:v[:width] for k,v in order.items()}))

    return groups, pool, windows


def projection(root, at, width=6):
    groups, pool, windows = replay(root,width,[at])
    _, selected, orders = windows[0]
    return dict(remaining=len(groups)-len(selected), selected_ids=sorted(selected),
                pool=sorted(pool-selected.keys()), orders=orders)


def screen(root, width):
    groups, pool, windows = replay(root,width,range(1800,14401,1800))
    log = root/'log'
    # Only now open retrospective labels. A final import may have been avoidable.
    final = read(log/'cutoff/selected.json')
    if final.keys()!=groups.keys():
        raise ValueError('Requires a complete reference run')
    deps = {k:set(v['imports']) for k,v in final.items()}
    hashes = {k:_fingerprint(v) for k,v in final.items()}
    totals = defaultdict(Counter)
    unique = defaultdict(set)
    report = []
    for second, versions, orders in windows:
        selected = versions.keys()
        compatible = {k for k,v in versions.items() if hashes[k]==v}
        counts = Counter(p for k in final.keys()-selected for p in deps[k])
        row = dict(minute=second//60,selected=len(selected),orders=orders)
        for mode, ids in orders.items():
            unique[mode].update(ids)
            totals[mode].update(slots=len(ids), ready=sum(deps[k]<=compatible for k in ids),
                                multi=sum(counts[k]>=2 for k in ids), pool=sum(k in pool for k in ids))
        report.append(row)
    for mode, ids in unique.items():
        totals[mode]['distinct'] = len(ids)
    return dict(run=root.name, seed_groups=len(set(groups.values()))-len(pool),pool=len(pool),
                pool_multi=sum(sum(k in ds for ds in deps.values())>=2 for k in pool),
                totals=totals, windows=report)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runs',nargs='+',type=Path)
    parser.add_argument('--width',type=int,default=6)
    args = parser.parse_args()
    if args.width < 1:
        parser.error('positive width required')
    print(json.dumps([screen(p,args.width) for p in args.runs],indent=2))
