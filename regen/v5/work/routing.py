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


def prediction(state, requested, roots, now):
    missing = [k for k,v in requested.items() if k not in roots and state.get('versions',{}).get(k)!=v]
    # Time spent waiting is wall clock. Individual theory times are a heuristic
    # because independent theories may overlap inside one Isabelle process.
    cost = state.get('seconds', {})
    work = sum(cost.get(k, 10.0) for k in missing)
    remaining = max(0.0, state.get('until', 0)-now)
    return dict(misses=missing, wait_s=remaining, load_s=work, score=remaining+work)


def demand_path(home, job):
    return home/'resident-demands'/(tr.fingerprint(job)+'.json')


def can_start_cold(count, gate=Path('/run/native-gate')):
    slots = health.capacity()
    heap = 10500 if count >= 80 else 5600 if count >= 30 else 3000
    return (gate.exists() and any(not health.locked(gate/f'slot-{i}.lock')
                                  for i in range(1, slots+1))
            and health.admit(gate, slots, health.reservation("cold", heap))[0])


def request_service(home, requested, roots, now):
    # Caller holds routing.lock. Preserve the age across claims and restarts.
    job = os.environ["PM_JOB"]
    path = demand_path(home, job)
    path.parent.mkdir(exist_ok=True)
    first = load(path).get('first', now)
    if now-first >= 90 and can_start_cold(len(requested)):
        path.unlink(missing_ok=True)
        tr.emit('resident_fallback', target_ids=roots, waited_s=now-first)
        return
    providers = {k:v for k,v in requested.items() if k not in roots}
    tmp = path.with_suffix('.'+uuid.uuid4().hex)
    tmp.write_text(json.dumps(dict(job=job, providers=providers, roots=roots, first=first)))
    tmp.replace(path)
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
    queue = home/'routing.lock'
    while True:
        if managed and time.monotonic()-start > 30:
            raise health.CapacityWait("resident_queue")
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
            options = []
            for ep,service,folder in ([] if building else residents(home)):
                pinned = service.get("pinned", {})
                if any(k in pinned and (k in roots or pinned[k]!=v) for k,v in requested.items()):
                    continue
                state = load(folder/'cost.json')
                estimate = prediction(state,requested,roots,time.time())
                if health.locked(folder/'client.lock'):
                    estimate['score'] = estimate['load_s']+max(1,estimate['wait_s'])
                options.append((estimate['score'],ep,service,folder,estimate))
            if managed and not building and not options:
                request_service(home, requested, roots, time.time())
            elif managed:
                demand_path(home, os.environ['PM_JOB']).unlink(missing_ok=True)
            if not options and not auto:
                raise health.ServiceLost("Resident unavailable")
            cold = 12 + 10 * (len(requested)-len(roots))
            best = min(options,default=None)
            if auto and best and cold < best[0] and can_start_cold(len(requested)):
                best = None
            if best is None:
                tr.emit('checker_route', route='cold', expected_s=cold, target_ids=roots)
                break
            _,ep,service,folder,estimate = best
            lock = (folder/'client.lock').open('a')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
            else:
                chosen = ep,service,folder,lock
        if chosen:
            break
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
    return os.getenv('PM_PROBE_POLICY','D' if os.getenv('PM_SCHEDULER')=='adaptive' else 'B')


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


def probe_cost(path, ctx, prefix, reserved=False):
    gen = generation(path)
    hints = load(path/'prefixes.json')
    keys = hints.get('keys',[]) if hints.get('generation')==gen else []
    hit = next((i for i in range(len(prefix),0,-1)
                if tr.fingerprint([ctx,prefix[:i]]) in keys),0)
    costs = load(path/'forecast.json')
    if costs.get('generation')!=gen:
        costs = {}
    body = costs.get('body',1.)
    missing = (len(prefix)-hit)*costs.get('segment',1.)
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
            second = probe_cost(extra,ctx,prefix,reserved=True)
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
