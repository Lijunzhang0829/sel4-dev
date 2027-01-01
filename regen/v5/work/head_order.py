"""Optional advisory ranking. No access to final labels or proof contents."""
from collections import Counter, defaultdict
import fcntl
import json


def explore_feedback(role, work, threshold):
    """One decision per view. A repeated command on the same target is not progress."""
    key = role.pop('explore_view', None)
    if not key:
        return
    seen = set(role.get('explore_work', ()))
    if key not in work and not work - seen:
        return
    role['explore_work'] = sorted(seen | work)
    role['explore_steps'] = role.get('explore_steps', 0) + 1
    if key in work or role['explore_steps'] >= threshold:
        visits = role.setdefault('explore_visits', {})
        visits[key] = visits.get(key, 0) + 1
        role['explore_epoch'] = role.get('explore_epoch', 0) + 1
        role['explore_work'] = []
        role['explore_steps'] = 0


def exploration(items, graph, role, tried, fan, selected):
    """Schedule a provider, a high-level consumer or a long statement."""
    mode = graph['exploration']
    epoch = role.get('explore_epoch',0)
    phase = 'provider'
    if mode == 'mixed':
        phase = ('provider','consumer','statement')[epoch % 3]
    elif mode == 'early':
        if epoch >= 1 and (epoch-1) % 5 == 0:
            phase = 'statement' if (epoch-1)//5 % 2 else 'consumer'
    elif mode.startswith('spaced'):
        period = int(mode[6:])
        if period < 2:
            raise ValueError('Invalid exploration period')
        if (epoch+1) % period == 0:
            phase = 'statement' if epoch//period % 2 else 'consumer'
    elif mode != 'rotate':
        raise ValueError('Invalid exploration mode')
    visits = role.get('explore_visits', {})
    def key(k):
        depth = graph['layers'][k]
        width = len(graph['external'][k])
        if phase == 'consumer':
            priority = (-depth,-width)
        elif phase == 'statement':
            priority = (-graph['statement_lengths'][k],-depth)
        else:
            priority = (-fan[k],-depth)
        return (k in tried, visits.get(k,0), *priority, k)
    k = min(items,key=key)
    return k, dict(reason=phase, epoch=role.get('explore_epoch',0),
                   dependents=fan[k], depth=graph['layers'][k],
                   missing_hint=sorted(set(graph['external'][k])-selected.keys())[:3])


def observe(state, event, threshold=2, cooldown=4, *, completion_only=True, explore_after=0):
    """Count distinct alternative work after a personal view, never refreshes."""
    kind = event['event_type']
    roles = state.setdefault('roles', {})
    agent = event.get('agent_id')
    if kind == 'planning_recommendation':
        for owner, complete, explore in event['recommendations']:
            if agent == owner:
                role = roles.setdefault(owner, dict(skips={}, held={}, visible=[]))
                # Responses describe only the immediately preceding personal view.
                role.pop('response', None)
                if explore_after:
                    if role.get('last_explore') != explore:
                        role.update(last_explore=explore, explore_steps=0, explore_work=[])
                    role['explore_view'] = explore
                role['visible'] = [complete] if completion_only else [k for k in (complete, explore) if k]
        return
    if kind in ('probe_queued', 'job_submitted'):
        work = ({event.get('logical_target')} - {None} if kind == 'probe_queued'
                else set(event['target_ids']))
        if not work:
            return
        for worker, role in roles.items():
            skips, held = role['skips'], role['held']
            for k in work:
                skips.pop(k, None)
                held.pop(k, None)
            if agent != worker:
                continue
            if explore_after:
                explore_feedback(role,work,explore_after)
            for k in list(held):
                held[k] = sorted(set(held[k]) | work)
                if len(held[k]) >= cooldown:
                    del held[k]
            for k in role['visible']:
                role['response'] = dict(target=k, action='matched' if k in work else 'alternative')
                if k in work or k in held:
                    continue
                # One batch is one decision even if it contains many goals.
                choices = skips.get(k, dict(seen=[], count=0))
                if work - set(choices['seen']):
                    choices['count'] += 1
                    choices['seen'] = sorted(set(choices['seen']) | work)
                if choices['count'] >= threshold:
                    held[k] = []
                    skips.pop(k, None)
                else:
                    skips[k] = choices
            role['visible'] = []
        return
    if kind == 'selection_committed':
        changed = set(event['versions']) | set(event.get('removed', []))
        changed.update(k for k,deps in state.get('needs', {}).items() if set(deps) & event['versions'].keys())
    elif kind in ('board_need','board_unneed','board_share','board_assign'):
        changed = set(event['ids'])
        if event.get('provider'):
            changed.add(event['provider'])
    else:
        return
    for role in roles.values():
        for k in changed:
            role['skips'].pop(k, None)
            role['held'].pop(k, None)
        role['visible'] = [k for k in role['visible'] if k not in changed]
        if explore_after:
            for k in changed:
                role.get('explore_visits',{}).pop(k,None)
            if role.get('last_explore') in changed:
                role.update(last_explore=None, explore_view=None, explore_work=[], explore_steps=0)


def feedback(path, cache, atomic, explore_after=0):
    """Incrementally consume completed events, keeping incomplete lines for next read."""
    with cache.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(cache.read_bytes()) if cache.exists() else {}
        if not path.exists():
            return {}
        with path.open('rb') as stream:
            stat = path.stat()
            if state.get('explore_after',0)!=explore_after or state.get('inode') != stat.st_ino or state['offset'] > stat.st_size:
                state = dict(explore_after=explore_after, inode=stat.st_ino, offset=0, tried=[], submitted=[], errors={}, needs={})
            stream.seek(state['offset'])
            tried, submitted = set(state['tried']), set(state['submitted'])
            errors, needs = state['errors'], state['needs']
            while line := stream.readline():
                if not line.endswith(b'\n'):
                    break
                state['offset'] = stream.tell()
                if not any(tag in line for tag in (b'"probe_started"', b'"probe_finished"',
                           b'"planning_recommendation"', b'"probe_queued"', b'"board_share"',
                           b'"board_assign"', b'"job_submitted"', b'"board_need"', b'"board_unneed"', b'"selection_committed"')):
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    state['invalid'] = state.get('invalid',0)+1
                    continue
                if e.get('scope','refine') != 'refine':
                    continue
                observe(state, e, explore_after=explore_after)
                op = e.get('event_type')
                k = e.get('logical_target')
                if op == 'job_submitted':
                    tried.update(e['target_ids'])
                    submitted.update(e['target_ids'])
                elif op == 'probe_started' and k:
                    tried.add(k)
                elif op == 'probe_finished' and k and e['status'] in ('finished','partial','error'):
                    errors[k] = errors.get(k,0)+1 if e['status']=='error' else 0
                elif op in ('board_need','board_unneed'):
                    for key in e['ids']:
                        deps = set(needs.get(key,[]))
                        (deps.add if op=='board_need' else deps.discard)(e['provider'])
                        needs[key] = sorted(deps)
                elif op == 'selection_committed':
                    for key,deps in needs.items():
                        if e['versions'].keys() & set(deps):
                            errors[key] = 0
            state.update(tried=sorted(tried), submitted=sorted(submitted))
            atomic(cache,state)
            return state


def demand_scores(owners, selected, needs, external):
    """Count unique live consumers across owners. Static edges only break ties."""
    live = owners.keys() - selected.keys()
    incoming = defaultdict(set)
    last, hint = Counter(), Counter()
    for c in live:
        missing = set(needs.get(c, ())) & live
        for provider in missing:
            incoming[provider].add(c)
        if len(missing) == 1:
            last.update(missing)
        if not missing:
            guesses = (set(external.get(c, ())) & live) - {c}
            if len(guesses) == 1:
                hint.update(guesses)
    scores = {}
    for k in live:
        seen, todo = {k}, list(incoming.get(k, ()))
        while todo:
            c = todo.pop()
            if c not in seen:
                seen.add(c)
                todo.extend(incoming.get(c, ()))
        scores[k] = (last[k], len(seen)-1, hint[k])
    return scores


def opening_key(row, graph, scores, fan, selected, drafts, errors, distant, held):
    """Rank a small working set using only information visible before the decision."""
    k = row['id']
    last, reach, _ = scores[k]
    missing = len(set(graph['external'][k]) - selected.keys())
    # Static calls are approximate. Limit their impact and let a real draft bypass it.
    length = graph['statement_lengths'][k]
    penalty = min(2, missing) if k not in drafts else 0
    band = length.bit_length() + penalty
    return (bool(row['waiting']), held, errors.get(k,0)>=3,
            not (k in drafts or (last and not penalty)), band,
            -last, -reach, distant, -min(fan[k],4), length, k)


def order(rows, data, selected, busy, graph, history):
    policy = graph['policy']
    rotate = graph.get('rotate',False)
    if rotate not in (True,False,'requested'):
        raise ValueError('Unknown feedback mode')
    if policy not in ('E','E_late_local'):
        raise ValueError('Unknown planning policy')
    groups, owners = data['theory_of'], data['owners']
    local = {(groups[k],owners[k]) for k in selected}
    fan = Counter(v for k in owners.keys()-selected.keys() for v in graph['external'][k])
    drafts = set(data['drafts']) | set(history.get('submitted',[]))
    tried = set(history.get('tried',[]))
    demand = graph.get('demand', False)
    respond = graph.get('respond', False)
    static_tie = demand and graph.get('static_tie', True)
    opening = graph.get('opening',False)
    if demand or opening:
        scores = demand_scores(owners, selected, data['needs'], graph['external'])
    queues = defaultdict(list)
    for row in rows:
        k = row['id']
        distant = (groups[k],owners[k]) not in local
        gap = bool(set(graph['external'][k])-selected.keys())
        tie = (distant,gap) if policy=='E' else (gap,distant)
        held = rotate and k in history.get('roles',{}).get(owners[k],{}).get('held',{})
        if rotate == 'requested' and not respond:
            held = held and k not in drafts and k not in tried and bool(row['requested_by'])
        # Keep a draft or an actively attempted request in focus. A possible
        # last static edge alone never overrides a live declared dependency.
        protected = held and respond and (k in drafts or (row['requested_by'] and k in tried)
                        or (demand and not gap and scores[k][2] and not row['requested_by']))
        if protected:
            held = False
        if held:
            row['deferred_by_activity'] = True
        pressure = ()
        if demand:
            last, reach, hint = scores[k]
            pressure = (-last, -reach)
            if static_tie:
                tie += (-min(hint, 3) if not gap else 0,)
        row['_completion'] = (
            k in busy, bool(row['waiting']), held, *pressure, -len(row['requested_by']),
            -len(row['ready']), k not in drafts, history.get('errors',{}).get(k,0)>=3,
            *tie, protected, k)
        if opening:
            row['_fallback'] = (k in busy, bool(row['waiting']), held, -len(row['requested_by']),
                                -len(row['ready']), k not in drafts, history.get('errors',{}).get(k,0)>=3,
                                distant,gap,k)
            row['_completion'] = (k in busy, *opening_key(
                row,graph,scores,fan,selected,drafts,history.get('errors',{}),distant,held))
        if k not in busy:
            queues[owners[k]].append(row)
    for items in queues.values():
        first = min(items,key=lambda r:r['_completion'])
        if opening:
            for row in items:
                row['_completion'] = (False, row is not first, *row['_fallback'])
        first['priority'] = 'complete'
        if demand or respond:
            info = {}
            if demand:
                last, reach, hint = scores[first['id']]
                info.update(last_need=last, downstream=reach, static_hint=hint)
            if respond:
                role = history.get('roles',{}).get(first['owner'],{})
                info.update(cooling=sorted(r['id'] for r in items if r.get('deferred_by_activity')))
                if 'response' in role:
                    info['previous'] = role['response']
            first['plan_info'] = info
        deferred = [dict(id=r['id'], requests=len(r['requested_by'])) for r in items
                    if r is not first and r.get('deferred_by_activity') and r['requested_by']]
        if deferred:
            first['deferred_requests'] = sorted(deferred,key=lambda x:(-x['requests'],x['id']))[:3]
        if opening:
            batch = [r['id'] for r in sorted(items,key=lambda r:r['_completion'])
                     if not r['waiting'] and not r.get('deferred_by_activity')][:4]
            first.setdefault('plan_info', {})['batch'] = batch
        rest = [r['id'] for r in items if r is not first and (not opening or r['id'] not in batch)]
        if rest and graph.get('exploration'):
            role = history.get('roles',{}).get(first['owner'],{})
            first['explore'],first['explore_info'] = exploration(rest,graph,role,tried,fan,selected)
        elif rest:
            held = {r['id'] for r in items if r.get('deferred_by_activity')} if rotate is True else set()
            second = min(rest,key=lambda k:(k in held,k in tried,-fan[k],-graph['layers'][k],k))
            first['explore'] = second
    rows.sort(key=lambda r:r['_completion'])
    for row in rows:
        row.pop('_completion')
        row.pop('_fallback',None)
    return rows
