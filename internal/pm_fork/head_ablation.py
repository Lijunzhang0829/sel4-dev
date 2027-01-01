"""Paired, frozen-state ranking audit. Future labels are confined to scoring."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re

from .history import _apply, _Clock, _events, _fingerprint, NS
from .spec_graph import build
from regen.v5.theory_plan import plan

RUNS = [
    'proofmason-refine-cost-a6-auto-8h-20261229-001',
    'proofmason-refine-collab-a6-auto-8h-20261228-001',
    'proofmason-refine-reuse-a6-auto-8h-20261226-001',
    'codex-refine-shared-v5-a6-c5-8h-20261229-001',
]
LIMITS = (144, 200)
POLICIES = (*'ABCDE', 'intact_only', 'E_no_static', 'E_base_roles', 'E_no_local', 'E_late_local')


def read(path):
    return json.loads(path.read_bytes())


def graph_score(g, truth):
    edges = {(k,v) for k,vs in g['edges'].items() for v in vs}
    actual = {(k,v) for k,vs in truth.items() for v in vs}
    return dict(files=len(g['sources']), definitions=g['definitions'], ambiguous=len(g['collisions']),
                unknown=len(g['unknown']), edges=len(edges), direct=len(actual),
                hits=len(edges & actual), largest_cycle=max(map(len,g['cycles']),default=0),
                precision=round(len(edges & actual)/max(1,len(edges)),4),
                recall=round(len(edges & actual)/max(1,len(actual)),4))


def recommendations(policy, owners, groups, graph, selected, busy, needs, drafts, errors, tried):
    todo = owners.keys() - selected
    requests = Counter(v for k in todo for v in needs.get(k, ()))
    grouped = policy in ('C','D','E','E_no_static','E_base_roles')
    dynamic = policy.startswith('E')
    static = policy in ('B','D','E','E_base_roles','E_no_local', 'E_late_local')
    local = {(groups[k],owners[k]) for k in selected}
    fan = Counter(v for k in todo for v in graph['external'][k]) if static else Counter()
    queues = defaultdict(list)
    for k in sorted(todo-busy):
        queues[owners[k]].append(k)

    def completion(k):
        deps = needs.get(k,set())
        key = (-requests[k], -len(deps & selected))
        if dynamic:
            key = (bool(deps-selected), *key, k not in drafts, errors[k]>=3)
        if grouped:
            key += ((groups[k],owners[k]) not in local,)
        if static:
            # Unknown operations get a neutral tie, never a proven leaf label.
            key += (bool(set(graph['external'][k])-selected),)
        if policy == 'E_late_local':
            key += ((groups[k],owners[k]) not in local,)
        return (*key,k)

    def explore(k):
        return (k in tried, -fan[k], -graph['layers'][k] if static else 0, k)

    result = {}
    for w,items in queues.items():
        items.sort(key=completion)
        second = min(items[1:], key=explore if dynamic else completion, default=None)
        result[w] = (items[0],second)
    return result


def measures(predictions, owners, groups, selected, truth, hard, needs):
    score = {}
    baseline = {a for a,_ in predictions['A'].values()}
    requested = {v for k in needs.keys()-selected for v in needs[k]}
    for p,rows in predictions.items():
        top = {a for a,_ in rows.values()}
        extra = {b for _,b in rows.values() if b}
        ready = {k for k in top if truth[k]<=selected}
        same = {(groups[k],owners[p][k]) for k in selected}
        base_ready = {k for k in baseline if truth[k]<=selected}
        direct = {k for k in top if truth[k]}
        score[p] = (Counter(with_imports=len(direct), ready_with_imports=len(direct & ready),
                            samples=1, slots=len(top), ready=len(ready),
                            local=sum((groups[k],owners[p][k]) in same for k in top),
                            displaced=len(base_ready-top), baseline_ready=len(base_ready),
                            requested=len(top & requested),
                            blocked=sum(bool(needs.get(k,set())-selected) for k in top)),
                    dict(unique_ready=ready, hard_first=hard & top, hard_two=hard & (top|extra)))
    return score


def stream(root):
    log = root/'log'
    status = read(log/'status.json')
    clock = _Clock(status,{})
    events = []
    for e in _events(log/'timeline.jsonl'):
        if e['campaign_id'] != status['run_id']:
            raise ValueError('Foreign event')
        t = clock.elapsed(e['utc_ns'])
        op = e['event_type']
        if t is not None and e.get('scope','refine')=='refine' and op in (
                'native_finished','job_submitted','job_finished','selection_committed',
                'probe_started','probe_finished'):
            events.append((t,op,e))
    for e in read(root/'work/state/refine/board.json')['events']:
        t = clock.elapsed(round(e['time']*NS))
        if t is not None and e['action'] in ('need','unneed','share'):
            events.append((t,e['action'],e))
    return sorted(events,key=lambda row:row[0])


def diagnostic(state, pid, missing_names):
    if not re.fullmatch('[a-f0-9]{32}',pid):
        return 'unknown_id'
    file = state/'probe'/pid/'diagnostic.log'
    if not file.is_file():
        return 'missing_log'
    names = {n.split('.')[-1] for n in re.findall(r'Undefined fact: "([^"]+)"',
                                                  file.read_text(errors='replace'))}
    if names & missing_names:
        return 'missing_import_name'
    return 'other_undefined' if names else 'other_error'


def locality(keys, agent, first, accepted, groups):
    out = Counter()
    for k in keys:
        if not agent or k not in first:
            out['unattributed'] += 1
            continue
        prior = any(groups[v]==groups[k] and a==agent and ts<first[k]
                    for v,(ts,a) in accepted.items())
        batch = any(v!=k and groups[v]==groups[k] for v in keys)
        out['both' if prior and batch else 'prior_only' if prior else
            'batch_only' if batch else 'neither'] += 1
    return out


def replay(root, graph, owners, groups, hard, names, truth):
    state = root/'work/state'
    selected, checks, jobs, submitters, accepted, first, probes = {},{},{},{},{},{},{}
    needs = defaultdict(set)
    drafts, tried = set(),set()
    errors, audit, loc = Counter(),Counter(),Counter()
    digest = _fingerprint({})
    sums = {p:Counter() for p in POLICIES}
    unique = {p:defaultdict(set) for p in POLICIES}
    windows = {}
    tick = seq = 0
    for t,op,e in stream(root):
        while tick < t:
            live = set(selected)
            busy = set().union(*jobs.values())
            predictions = {p:recommendations(p,owners[p],groups,graph,live,busy,needs,
                                             drafts,errors,tried) for p in POLICIES}
            for p,(counts,sets) in measures(predictions,owners,groups,live,truth,hard,needs).items():
                sums[p].update(counts)
                for k,items in sets.items():
                    unique[p][k].update(items)
            tick += 60*NS
        if op=='native_finished' and e['operation'] in ('check','check-batch') and e['status'] in ('passed','partial'):
            ids = e['target_ids'] if e['status']=='passed' else e['verified']
            checks[e['native_run_id']] = e['utc_ns'],set(ids)
        elif op=='job_submitted':
            jobs[e['job_id']] = e['target_ids']
            submitters[e['job_id']] = e.get('agent_id')
            for k in e['target_ids']:
                first.setdefault(k,t)
                tried.add(k)
                drafts.add(k)
        elif op=='job_finished':
            jobs.pop(e['job_id'],None)
        elif op=='share':
            drafts.update(e['ids'])
        elif op in ('need','unneed'):
            for k in e['ids']:
                (needs[k].add if op=='need' else needs[k].discard)(e['provider'])
        elif op=='probe_started':
            k = e.get('logical_target')
            if k not in names:
                audit['unassigned_start'] += 1
                continue
            first.setdefault(k,t)
            tried.add(k)
            probes[e['probe_id']] = (k,set(selected))
        elif op=='probe_finished':
            pid = e['probe_id']
            if pid not in probes:
                audit['unpaired_or_unassigned'] += 1
                continue
            k,at_start = probes.pop(pid)
            status = e['status']
            if status not in ('finished','partial','error'):
                audit['excluded_'+status] += 1
                continue
            errors[k] = errors[k]+1 if status=='error' else 0
            missing = truth[k]-at_start
            bucket = 'early_' if missing else 'ready_'
            audit[bucket+status] += 1
            audit['paired'] += 1
            audit['warm_request'] += bool(e.get('warm_prefix'))
            audit['resumed'] += (e.get('resumed_segments') or 0)>0
            audit['reported_segments'] += 'resumed_segments' in e
            if status=='error':
                audit[bucket+diagnostic(state,pid,{names[v] for v in missing})] += 1
        elif op=='selection_committed':
            seq += 1
            if seq!=e['selection_seq']:
                raise ValueError('Non-contiguous selections')
            _apply(state,e,selected,digest,checks)
            digest = e['after']
            agent = submitters.get(e['job_id'])
            loc.update(locality(e['added'],agent,first,accepted,groups))
            for k in e['removed']:
                accepted.pop(k,None)
            for k in e['versions']:
                accepted[k] = (t,agent)
            for k,values in needs.items():
                if values & e['versions'].keys():
                    errors[k] = 0
            for limit in LIMITS:
                if limit in windows or len(selected)<limit:
                    continue
                windows[limit] = dict(seconds=round(t/NS,2), selected=len(selected),digest=digest,
                    probes=dict(audit),locality=dict(loc),
                    scores={p:dict(**sums[p],**{k:len(v) for k,v in unique[p].items()},
                                   hard_ids=sorted(unique[p]['hard_two'])) for p in POLICIES})
            if len(windows)==len(LIMITS):
                return windows
    raise ValueError(f'Incomplete history {root}')


def main():
    import board  # PYTHONPATH=regen/v5/work
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('spec',type=Path)
    parser.add_argument('output',type=Path)
    parser.add_argument('--reports',type=Path,default=Path('reports'))
    parser.add_argument('--roles',type=int,default=6)
    args = parser.parse_args()
    bench = read(args.reports/RUNS[0]/'task/benchmark.json')
    contracts = bench['contracts']
    names = {c['id']:c['name'] for c in contracts}
    hard = set(read(Path('docs/pm-v5/reuse-audit/historical_groups.json'))['groups']['both'])
    theories = plan(bench,max_size=4,min_similarity=.25)['theories']
    groups = {k:g['name'] for g in theories for k in g['contract_ids']}
    workers = [f'w{i}' for i in range(args.roles)]
    base = board.plan(contracts,workers)
    intact = board.plan(contracts,workers,theories)
    owners = {p:base if p in ('A','B','E_base_roles') else intact for p in POLICIES}
    graphs = {
        'all':build(args.spec,contracts,'all',focus=False,strict=False,disambiguate=False),
        'arm':build(args.spec,contracts,focus=False,strict=False,disambiguate=False),
        'unique':build(args.spec,contracts,focus=False,strict=False),
        'focus':build(args.spec,contracts,strict=False),
        'strict':build(args.spec,contracts)}
    g = graphs['strict']
    report = dict(benchmark=_fingerprint(contracts),roles=args.roles,groups=len(theories),
                  sources={k:_fingerprint(v['sources']) for k,v in graphs.items()},
                  graph_sha256=_fingerprint(g), allocations={}, runs={})
    for p in 'AC':
        owner = owners[p]
        report['allocations'][p] = dict(load=Counter(owner.values()),
            split=sum(len({owner[k] for k in row['contract_ids']})>1 for row in theories),
            known_without_edges=Counter(owner[k] for k in names if g['symbols'][k] and not g['edges'][k]))
    for run in RUNS:
        root = args.reports/run
        if read(root/'task/benchmark.json')['contracts']!=contracts:
            raise ValueError('Contract mismatch')
        truth = {k:set(v['imports']) for k,v in read(root/'log/cutoff/selected.json').items()}
        if truth.keys()!=names.keys():
            raise ValueError('Incomplete labels')
        print(run,flush=True)
        report['runs'][run] = dict(graph={k:graph_score(v,truth) for k,v in graphs.items()},
                                   windows=replay(root,g,owners,groups,hard,names,truth))
    args.output.mkdir(parents=True,exist_ok=True)
    for file,obj in [('results.json',report),('arm.json',g)]:
        (args.output/file).write_text(json.dumps(obj,sort_keys=True,indent=2)+'\n')


if __name__=='__main__':
    main()
