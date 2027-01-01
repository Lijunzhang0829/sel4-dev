"""Standalone read-only planning advice for a copied ProofMason checkpoint."""
import argparse
from collections import Counter
import fcntl
import json
from pathlib import Path
import hashlib
if __name__ == '__main__':
    import sys
    sys.path.insert(0, '/work')
    import theory_graph
else:
    from regen.v5.work import theory_graph


def load(path):
    return json.loads(path.read_bytes())


def current(home, attempted=None, imports=None):
    # Match the inventory lock, without running transaction recovery or writing state.
    with (home/'lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        board = load(home/'board.json')
        entries = load(home/'selected.json')
        selected = set(entries)
        if imports is not None:
            imports.update(theory_graph.dependencies(entries, {}))
        jobs = [load(p) for p in sorted((home/'jobs').glob('*.json'))]
    if attempted is not None:
        attempted.update(k for j in jobs for k in j["inputs"])
    pending = [j for j in jobs if j['state'] in ('queued', 'running')]
    busy = {k for j in pending for k in j['inputs']}
    return board, selected, busy, len(pending)


def advise(groups, board, selected, busy, worker, limit=4):
    if worker not in board['active_workers'] or limit < 1:
        raise ValueError('Expected an active worker and positive limit')
    owners = board['owners']
    todo = owners.keys() - selected
    needs = board['needs']
    requests = Counter(p for k in todo for p in needs.get(k, {}))
    result = {'complete': [], 'explore': []}
    for k in sorted(todo - busy):
        if board.get('on_reopen', {}).get(k, owners[k]) != worker:
            continue
        providers = set(needs.get(k, {}))
        missing = sorted(providers - selected)
        row = dict(id=k, group=groups.get(k), requested_by=requests[k],
                   ready=len(providers & selected), missing=missing)
        result['explore' if missing else 'complete'].append(row)
    for rows in result.values():
        rows.sort(key=lambda row: (-row['requested_by'], -row['ready'], row['id']))
        del rows[limit:]
    return result


def expand(groups, contracts, needs, selected, capacity=4, *, imports=None, audit=None):
    """Recompute tentative placement from live edges. Never propagate guesses."""
    context = {r['id']:r['context'] for r in contracts}
    names = {r['id']:r['name'] for r in contracts}
    links = {k:set() for k in context}
    for k, providers in needs.items():
        if k in selected or k not in context:
            continue
        for p in providers:
            if p in context and p != k:
                links[k].add(p)
                links[p].add(k)
    edges = {k:tuple(sorted(v)) for k,v in needs.items() if k not in selected and v}
    edges.update(imports or {})
    groups, edges, blocked, conflicts = theory_graph.reconcile(groups, edges)
    if audit is not None:
        audit.extend(conflicts)
    for k in blocked:
        for p in links.get(k, ()):
            links[p].discard(k)
    result = groups.copy()
    size = Counter(groups.values())
    requests = Counter(p for k in context.keys()-selected for p in needs.get(k,()))
    def priority(k):
        deps = set(needs.get(k,()))
        return bool(deps-selected), -requests[k], -len(deps & selected), k
    for k in sorted(context.keys()-groups.keys()-selected-blocked,key=priority):
        if k in result:
            continue
        pair = None
        related = {groups[p] for p in links[k] if p in groups}
        if len(related)==1:
            group = next(iter(related))
        elif not related and len(links[k])==1:
            p = next(iter(links[k]))
            if p in result or (p not in selected and links[p]!={k}):
                continue
            group = 'Pair_'+min(k,p)+'_'+max(k,p)
            if context[k]!=context[p] or names[k]==names[p]:
                continue
            pair = p
        else:
            continue
        if size[group]+int(pair is not None)<capacity and all(context[k]==context[i] and names[k]!=names[i]
                                         for i,g in result.items() if g==group):
            proposal = {k:group}
            if pair is not None:
                proposal[pair] = group
            path = theory_graph.cycle({**result,**proposal}, edges)
            if path:
                if audit is not None:
                    audit.append(dict(rejected=proposal, group_cycle=path))
                continue
            result.update(proposal)
            size[group] += len(proposal)
    return result


def progress(events, signals):
    """Keep only per-target observations. A failed Probe is a proxy, not a failed proof."""
    for event in events:
        op = event.get('event_type')
        if op == 'selection_committed':
            for k in event.get('versions', {}):
                signals.pop(k, None)
            continue
        k = event.get('logical_target')
        status = event.get('status')
        if (op != 'probe_finished' or not k or event.get('agent_id') == 'reconstruction'
                or status not in ('error', 'timeout', 'partial', 'finished')):
            continue
        row = signals.setdefault(k, dict(probes=0, failures=0))
        row['probes'] += 1
        row['last_ns'] = event['utc_ns']
        row['failures'] = row['failures'] + 1 if status in ('error','timeout') else 0
        row['status'] = status
        row.pop('skip', None)


def observations(home, board, selected, worker, skip=None, reason=None, *, persist=True):
    timeline = home.parent/'timeline.jsonl'
    if not timeline.exists():
        return {}
    cache = home/'planning-progress.json'
    lockfile = (home/'planning-progress.lock').open('a') if persist else (home/'lock').open('rb')
    with lockfile as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if persist else fcntl.LOCK_SH)
        data = load(cache) if cache.exists() else {}
        with timeline.open('rb') as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            stat = timeline.stat()
            if data.get('inode') != stat.st_ino or data['offset'] > stat.st_size:
                data = dict(inode=stat.st_ino, offset=0, signals={})
            stream.seek(data['offset'])
            tail = stream.read()
        signals = data['signals']
        for k, row in signals.items():
            deps = sorted(set(board['needs'].get(k,())) - selected)
            if deps != row.get('missing'):
                row.update(failures=0, probes=0, status=None)
                row.pop('skip', None)
        def records():
            for line in tail.splitlines(keepends=True):
                if not line.endswith(b'\n'):
                    break
                data['offset'] += len(line)
                if b'probe_finished' in line or b'selection_committed' in line:
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue  # A torn record is retained by pmtrace.
        for event in records():
            if event.get('event_type') == 'selection_committed':
                changed = set(event.get('versions', {})) | set(event.get('removed', ()))
                for k in list(signals):
                    if changed.intersection(board['needs'].get(k,())):
                        signals.pop(k)
            progress((event,), signals)
        if skip:
            if board['owners'].get(skip) != worker or skip in selected or not reason:
                raise ValueError('Expected own open target and reason')
            signals.setdefault(skip, dict(probes=0, failures=0))['skip'] = reason
        for k, row in signals.items():
            row['missing'] = sorted(set(board['needs'].get(k,())) - selected)
        if persist:
            tmp = cache.with_suffix('.tmp')
            tmp.write_text(json.dumps(data))
            tmp.replace(cache)
        return signals


def progressive(groups, board, selected, busy, worker, limit=4, *, contracts, pressure=False, attempted=(),
                imports=None, audit=None, placement=None, signals=None):
    if worker not in board['active_workers'] or limit<1:
        raise ValueError('Expected an active worker and positive limit')
    needs = board['needs']
    if placement is None:
        placement = expand(groups, contracts, needs, selected, imports=imports, audit=audit)
    signals = signals or {}
    warm = Counter(placement[k] for k in selected if k in placement)
    owners = board['owners']
    todo = owners.keys()-selected
    requests = Counter(p for k in todo for p in needs.get(k, ()))
    rows = []
    for k in sorted(todo-busy):
        if owners[k]!=worker:
            continue
        providers = set(needs.get(k, ()))
        g = placement.get(k)
        rows.append(dict(id=k,group=g,requested_by=requests[k],ready=len(providers & selected),
                         siblings=warm[g],missing=sorted(providers-selected)))
    def stalled(r):
        signal = signals.get(r['id'], {})
        return bool(signal.get('skip') or signal.get('failures',0) >= 3 or
                    (r['missing'] and signal.get('probes',0)))
    def finish(r):
        return stalled(r), -r['requested_by'], -r['ready'], -r['siblings'], r['id']
    def investigate(r):
        # Rotate tie breaks at selection milestones, identically across processes.
        key = str(len(selected)//limit)+'/'+r['id']
        seen = r['id'] in attempted or signals.get(r['id'],{}).get('probes',0) > 0
        return stalled(r), seen, -r['requested_by'], len(r['missing']), hashlib.sha256(key.encode()).digest()
    complete = sorted((r for r in rows if not r['missing']),key=finish)[:limit]
    explore = []
    covered = set()
    for r in sorted(rows,key=investigate):
        g = r['group'] or r['id']
        if g not in covered and r not in complete:
            covered.add(g)
            explore.append(r)
            if len(explore)==limit:
                break
    return dict(complete=complete, explore=explore)


if __name__ == '__main__':
    import time
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('worker')
    parser.add_argument('--record',action='store_true')
    parser.add_argument('--since',help='Return unchanged only for this exact previous packet')
    parser.add_argument('--skip', metavar='TARGET')
    parser.add_argument('--reason', choices=['blocked','stalled','alternative'])
    args = parser.parse_args()
    if bool(args.skip) != bool(args.reason) or (args.skip and not args.record):
        parser.error('Use --record --skip TARGET --reason REASON')
    task = Path(__file__).parent
    plan = load(task/'replan.json')
    home = Path('/work/state/refine')
    attempted = set()
    imports, audit = {}, []
    data, published, pending, jobs = current(home,attempted,imports)
    pressure = jobs>=plan['receipt']['slots']
    signals = observations(home,data,published,args.worker,args.skip,args.reason,persist=args.record)
    # Share only identical advice inputs for this worker. Counts beyond the
    # failure threshold and unrelated Probe events cannot change the order.
    state = [plan['receipt'],data['needs'],data['owners'],sorted(published),sorted(pending),
             sorted(attempted),imports,args.worker,
             {k:[bool(v.get('skip')),bool(v['probes']),v['failures']>=3]
              for k,v in signals.items() if data['owners'].get(k)==args.worker}]
    key = hashlib.sha256(json.dumps(state,sort_keys=True).encode()).hexdigest()
    cache = home/('planning-'+hashlib.sha256(args.worker.encode()).hexdigest()+'.json')
    cached = load(cache) if cache.exists() else {}
    hit = cached.get('key') == key and args.worker in data['active_workers']
    if hit:
        advice, audit = cached['advice'], cached['audit']
    else:
        advice = progressive(plan['groups'],data,published,pending,args.worker,
                         contracts=load(task/'benchmark.json')['contracts'],
                         attempted=attempted,pressure=pressure,imports=imports,audit=audit,signals=signals)
        if args.record:
            import tempfile
            with tempfile.NamedTemporaryFile('w',dir=home,delete=False) as f:
                json.dump(dict(key=key,advice=advice,audit=audit), f)
            Path(f.name).replace(cache)
    packet = dict(worker=args.worker, pressure=pressure, conflicts=audit, **advice)
    version = hashlib.sha256(json.dumps(packet,sort_keys=True).encode()).hexdigest()[:24]
    unchanged = args.since==version
    if args.record:
        with (home/'planning.jsonl').open('a') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX)
            stream.write(json.dumps(dict(utc_ns=time.time_ns(),jobs=jobs,cache_hit=hit,version=version,unchanged=unchanged,
                                         selected=len(published),skip=args.skip,reason=args.reason,
                                         signals={k:v for k,v in signals.items() if data['owners'].get(k)==args.worker},
                                         **packet))+'\n')
            stream.flush()
    if args.record or args.since:
        advice = dict(unchanged=True) if unchanged else dict(**advice,conflicts=audit,pressure=pressure)
        advice['version'] = version
    print(json.dumps(advice))
