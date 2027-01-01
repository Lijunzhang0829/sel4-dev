"""Predictions guide dispatch only. They can never certify a proof."""
import contextlib
import fcntl
import json
import os
import uuid
from pathlib import Path
import subprocess
import time

if __package__:
    from . import health, pmtrace as tr
else:
    import health
    import pmtrace as tr


RESIDENT_FALLBACK_S = 90


def endpoint(home, lane):
    if not 1 <= lane <= health.capacity():
        raise ValueError("Resident lane outside slot budget")
    return home / ("service.json" if lane == 1 else f"service-{lane}.json")


def versions(ordered, entries):
    # A change in any ancestor also invalidates the descendant's cost hint.
    result = {}
    for key in ordered:
        item = entries[key]
        result[key] = tr.fingerprint([item, [result[d] for d in item['imports']]])
    return result


def load(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}


def residents(home):
    for ep in sorted(home.glob("service*.json")):
        if not health.locked(ep.with_suffix(".lock")):
            continue
        service = load(ep)
        if not service:
            continue
        folder = Path(service["path"])
        if (folder/"stop").exists() or (folder/"exit.json").exists():
            continue
        yield ep, service, folder


def update(state, requested, roots, imports, loaded, passed):
    """Invalidate descendants of unloaded or changed theories, including diamonds."""
    versions = state.setdefault("versions", {})
    parents = state.setdefault("parents", {})
    stale = set(roots) | set(loaded) | {k for k in requested if versions.get(k)!=requested[k]}
    while True:
        more = {k for k,v in parents.items() if stale.intersection(v)}-stale
        if not more:
            break
        stale.update(more)
    for key in stale:
        versions.pop(key,None)
        parents.pop(key,None)
    # Unchanged, successfully loaded dependencies can survive a failed target.
    # A loading marker alone does not prove that a new dependency finished.
    if passed:
        versions.update(requested)
        parents.update(imports)


def prediction(state, requested, roots, now, *, busy=None):
    missing = [k for k,v in requested.items() if k not in roots and state.get('versions',{}).get(k)!=v]
    # Time spent waiting is wall clock. Individual theory times are a heuristic
    # because independent theories may overlap inside one Isabelle process.
    cost = state.get('seconds', {})
    work = sum(cost.get(k, 10.0) for k in missing)
    delta = state.get('until', now)-now
    if busy is None:
        remaining = max(0., delta)  # Offline replay has no client locks.
    else:
        # Once the forecast expires, charge the overrun as a wait estimate.
        # A released lane never inherits the previous client's wait.
        remaining = max(1., abs(delta)) if busy else 0.
    return dict(misses=missing, wait_s=remaining, load_s=work, score=remaining+work)


def demand_path(home, job):
    return home/'resident-demands'/(tr.fingerprint(job)+'.json')


def can_start_cold(count, gate=Path('/run/native-gate')):
    slots = health.capacity()
    heap = 10500 if count >= 80 else 5600 if count >= 30 else 3000
    return (gate.exists() and any(not health.locked(gate/f'slot-{i}.lock')
                                  for i in range(1, slots+1))
            and health.admit(gate, slots, health.reservation("cold", heap))[0])


# Short gaps between edits should not force another full Isabelle startup.
PROBE_IDLE_GRACE = 10
PROBE_START_GRACE = 30


def probe_demand(root):
    # A killed client may leave a marker, but cannot retain its lease.
    return {kind for kind in ('waiting', 'warming', 'slow')
            if any(health.locked(p) for p in (root/'probe').glob(kind+'-*'))}


def probe_loaded(lane, gen):
    try:
        return bool(gen) and (lane/'loaded').read_text().strip() == gen
    except FileNotFoundError:
        return False


def idle_for_cold(lane, gen):
    """Rechecked by the manager under the client lock. No permanent slot."""
    if not probe_loaded(lane, gen):
        return False
    try:
        ready = (lane/'loaded').stat().st_mtime
    except FileNotFoundError:
        return False
    forecast = load(lane/'forecast.json')
    last = forecast.get('last_request', 0) if forecast.get('generation') == gen else 0
    now = time.time()
    if now-ready < PROBE_START_GRACE or now-last < PROBE_IDLE_GRACE:
        return False
    demand = probe_demand(lane.parent)
    if not demand:
        return True
    # A long-only lane cannot serve all ordinary/warm requests.
    if lane.name == 'probe-long' and 'slow' in demand:
        return False
    if probe_policy() == 'A' and lane.name == 'probe':
        return False
    return any(other != lane and health.live_probe(other, g) and probe_loaded(other, g)
               for other in [lane.parent/'probe', *lane.parent.glob('probe-[0-9]*')]
               if (g := generation(other)))


def reclaimable_probe(home, gate=Path('/run/native-gate')):
    """Advisory only. The native gate still owns admission and retirement."""
    if (os.getenv('PM_MANAGED_PROBE') != '1' or not gate.exists()
            or health.locked(home/'probe-pressure.lock') or health.locked(home/'probe-idle-pressure.lock')):
        return False
    slots = health.capacity()
    size = health.reservation('cold', 3000)
    allowed, stats = health.admit(gate, slots, size)
    if not allowed and (not stats.get('probe_release_feasible') or
                        stats['reserved_gib']*health.GIB + 2*health.GIB > stats['limit_bytes']):
        return False
    for lane in home.parent.glob('probe*'):
        if not lane.is_dir():
            continue
        gen = generation(lane)
        if (health.live_probe(lane, gen) and health.managed_probe(lane, gen)
                and not health.locked(lane/'lock') and not (lane/'request').exists()
                and idle_for_cold(lane, gen)):
            return True
    return False


def _save_demand(path, **fields):
    path.parent.mkdir(exist_ok=True)
    tmp = path.with_suffix('.'+uuid.uuid4().hex)
    tmp.write_text(json.dumps(fields))
    tmp.replace(path)


def _wait_start(demand, now):
    # The manager consumes *.json as soon as a compatible service exists,
    # even if it is busy. Keep the job's age separate from startup demand.
    waiting = demand.with_suffix('.wait')
    saved = first = load(waiting).get('first')
    if first is None:
        first = load(demand).get('first', now)
    # A service can disappear during a build. Give its replacement a fresh
    # startup budget even if this job was never claimed during that interval.
    ended = load(demand.parent.parent/'build-ended.json').get('at', 0)
    first = min(now, max(first, ended))
    if first != saved:
        _save_demand(waiting, first=first)
    return first


def fallback_delay(count):
    return 300 if count >= 30 else RESIDENT_FALLBACK_S


def request_service(home, requested, roots, now):
    # Caller holds routing.lock. Preserve the age across claims and restarts.
    job = os.environ["PM_JOB"]
    path = demand_path(home, job)
    first = _wait_start(path, now)
    # Large closures reserve the same memory as a Resident. Only use them
    # as a last resort when there is no compatible generation.
    grace = fallback_delay(len(requested))
    if now-first >= grace and can_start_cold(len(requested)):
        path.unlink(missing_ok=True)
        path.with_suffix('.wait').unlink(missing_ok=True)
        tr.emit('resident_fallback', target_ids=roots, waited_s=now-first)
        return
    providers = {k:v for k,v in requested.items() if k not in roots}
    _save_demand(path, job=job, providers=providers, roots=roots, first=first)
    raise health.CapacityWait("resident_startup")


@contextlib.contextmanager
def route(home, requested, roots, timeout, auto=False):
    if __package__:
        from . import schedule
    else:
        import schedule
    start = time.monotonic()
    tr.emit("resident_queued", target_ids=roots, auto=auto)
    managed = bool(auto and os.getenv("PM_JOB") and health.locked(home/"manager.lock"))
    first = None
    if managed:
        demand = demand_path(home, os.environ['PM_JOB'])
        waiting = demand.with_suffix('.wait')
    queue = home/'routing.lock'
    while True:
        if not managed and timeout and time.monotonic()-start > timeout:
            raise subprocess.TimeoutExpired("resident queue", timeout)
        chosen = None
        with queue.open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            # Let small requests use a free probe-sized slot during a build.
            intent = schedule.admitted(home)
            building = bool(intent and (intent['release'] or not list(residents(home))))
            if building and (not auto or len(requested)>=30):
                raise health.CapacityWait("build")
            # Without a resident the cold route below is unconditional. During
            # a build a free physical slot need not have 7 GiB of headroom.
            # Recheck on each claim. The gate still serializes actual admission.
            if building and not can_start_cold(len(requested)):
                raise health.CapacityWait("build_capacity")
            now = time.time()
            options = []
            for ep,service,folder in ([] if building else residents(home)):
                pinned = service.get("pinned", {})
                if any(k in pinned and (k in roots or pinned[k]!=v) for k,v in requested.items()):
                    continue
                state = load(folder/'cost.json')
                estimate = prediction(state,requested,roots,now,
                                      busy=health.locked(folder/'client.lock'))
                options.append((estimate['score'],ep,service,folder,estimate))
            best = min(options,default=None)
            if managed and not building and not best:
                request_service(home, requested, roots, now)
            elif managed:
                if best and best[-1]['wait_s'] and first is None:
                    first = _wait_start(demand, now)
                demand.unlink(missing_ok=True)
            if not options and not auto:
                raise health.ServiceLost("Resident unavailable")
            cold = 12 + 10 * (len(requested)-len(roots))
            if auto and best:
                waited = now-first if first is not None else time.monotonic()-start
                expired = waited >= RESIDENT_FALLBACK_S
                if expired:
                    # Prefer a compatible idle generation to further queueing.
                    best = min((o for o in options if not o[-1]['wait_s']), default=best)
                fallback = expired and best[-1]['wait_s'] > 0
                small = len(requested) < 30
                available = small and (fallback or cold < best[0]) and can_start_cold(len(requested))
                reclaim = small and fallback and managed and not available and reclaimable_probe(home)
                if reclaim:
                    tr.emit('cold_reclaim_candidate', target_ids=roots, waited_s=waited)
                if available or reclaim:
                    if fallback:
                        tr.emit('resident_fallback', target_ids=roots, waited_s=waited,
                                checker_id=best[3].name, reason='resident_queue')
                    best = None
            if best is None:
                if managed:
                    waiting.unlink(missing_ok=True)
                tr.emit('checker_route', route='cold', expected_s=cold, target_ids=roots)
                break
            _,ep,service,folder,estimate = best
            lock = (folder/'client.lock').open('a')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
            else:
                if managed:
                    waiting.unlink(missing_ok=True)
                chosen = ep,service,folder,lock
        if chosen:
            break
        if managed:
            # Don't tie up a worker polling a busy client lock. The owner
            # posts a coalescing wake ticket on release.
            raise health.CapacityWait("resident_queue")
        time.sleep(.1)
    if not chosen:
        yield None
        return
    ep,service,folder,lock = chosen
    try:
        with lock:
            state = load(folder/'cost.json')
            tr.emit("checker_route", route='resident', checker_id=folder.name,
                    target_ids=roots, queue_s=time.monotonic()-start, **estimate)
            yield ep,service,folder,state,start
    finally:
        schedule.notify(home,'resident')


def probe_policy():
    return os.getenv('PM_PROBE_POLICY','D')


def probe_lane(root, ctx, prefix, slow):
    primary = root/'probe'
    if slow and health.live_probe(root/'probe-long', generation(root/'probe-long')):
        return root/'probe-long'
    choices = []
    hashes = [tr.fingerprint([ctx,prefix[:i]]) for i in range(1,len(prefix)+1)]
    for path in [primary, *sorted(root.glob("probe-[0-9]*"))]:
        gen = generation(path)
        if not health.live_probe(path, gen):
            continue
        seen = load(path/'prefixes.json')
        keys = seen.get('keys',[]) if seen.get('generation') == gen else []
        matched = max((i for i,key in enumerate(hashes,1) if key in keys), default=0)
        choices.append((health.locked(path/'lock'), -matched, path))
    policy = probe_policy()
    if choices and policy=='C':
        return min(choices,key=lambda x:(x[1],x[0],x[2]))[2]
    if choices and policy=='D':
        return min((p for _,_,p in choices),key=lambda p:probe_cost(p,ctx,prefix)['finish'])
    return min(choices)[2] if choices else primary


def observe_prefix(forecast, ctx, prefix, offset, seconds):
    """Remember a bounded set of measured suffixes in this service generation."""
    if len(prefix) <= offset:
        return
    forecast['segment'] = seconds/(len(prefix)-offset)
    key = tr.fingerprint([ctx, prefix, offset])
    costs = forecast.setdefault('suffixes', {})
    costs.pop(key, None)
    costs[key] = seconds
    if len(costs) > 64:
        del costs[next(iter(costs))]


def probe_cost(path, ctx, prefix, reserved=False, reference=None):
    gen = generation(path)
    hints = load(path/'prefixes.json')
    keys = hints.get('keys',[]) if hints.get('generation')==gen else []
    hit = next((i for i in range(len(prefix),0,-1)
                if tr.fingerprint([ctx,prefix[:i]]) in keys),0)
    costs = load(path/'forecast.json')
    if costs.get('generation')!=gen:
        costs = {}
    body = costs.get('body',1.)
    missing = 0.
    if hit < len(prefix):
        key = tr.fingerprint([ctx, prefix, hit])
        measured = costs.get('suffixes', {}).get(key)
        # A lane with no history can borrow a cost, never a cache hit.
        if measured is None and reference is not None:
            prior = load(reference/'forecast.json')
            if prior.get('generation') == generation(reference):
                measured = prior.get('suffixes', {}).get(key)
        missing = measured if measured is not None else (len(prefix)-hit)*costs.get('segment',1.)
    wait = max(.1,costs.get('until',time.monotonic()+4)-time.monotonic()) if not reserved and health.locked(path/'lock') else 0
    return dict(hit=hit,wait=wait,missing=missing,body=body,finish=wait+missing+body)


def prefer_alternate(policy, first, second):
    if policy=='C':
        return (second['hit']>first['hit'] or
                (second['hit']==first['hit'] and first['wait']>0))
    if policy=='D':
        return second['finish']<first['finish']
    return policy=='B' and first['wait']>0


def probe_dispatch(root, ctx, prefix, slow, warm):
    """Borrow an already warm long lane without queueing behind a long request."""
    requested = os.getenv('PM_RECOVERY_LANE')
    if requested and os.getenv('PM_AGENT')=='reconstruction' and (warm or slow):
        valid = {'probe','probe-long',*(f'probe-{i}' for i in range(2,health.capacity()+1))}
        if requested not in valid or slow!=(requested=='probe-long'):
            raise ValueError('Invalid recovery lane')
        return root/requested,None
    policy = probe_policy()
    if policy=='A' and not slow:
        return root/'probe',None
    primary = probe_lane(root, ctx, prefix, slow)
    if slow or warm or (policy=='B' and not health.locked(primary/'lock')):
        return primary, None
    extra = root/'probe-long'
    gen = generation(extra)
    if not gen or not health.live_probe(extra, gen):
        return primary, None
    lock = (extra/'lock').open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The generation file precedes gate admission. Require evidence that
        # this incarnation has actually processed a request.
        if (health.live_probe(extra, gen) and not (extra/'request').exists()
                and load(extra/'ready.json').get('generation') == gen):
            first = probe_cost(primary,ctx,prefix)
            second = probe_cost(extra,ctx,prefix,reserved=True,reference=primary)
            borrow = prefer_alternate(policy,first,second)
            tr.emit('probe_decision',policy=policy,primary=first,alternate=second,borrow=borrow)
            if borrow:
                return extra, lock
    except BlockingIOError:
        pass
    lock.close()
    return primary, None


def generation(path):
    try:
        return (path/'generation').read_text().strip()
    except FileNotFoundError:
        return None

def pool(home):
    slots = health.capacity()
    gate = Path("/run/native-gate")
    occupied = [i for i in range(1,slots+1) if health.locked(gate/f"slot-{i}.lock")]
    free = slots-len(occupied)
    lanes = [d for d in home.parent.glob("probe*") if health.live_probe(d,generation(d))]
    servers = [s["lane"] for _,s,_ in residents(home)]
    def fits(service):
        return bool(free and health.admit(gate,slots,health.reservation(service,10500))[0])
    return dict(slots=slots,occupied=occupied,free=free,probes=len(lanes),
                probe_lanes=sorted(d.name for d in lanes),
                busy_probes=sum(health.locked(d/"lock") for d in lanes),
                residents=servers,can_probe=fits("probe"),can_resident=fits("resident"))
