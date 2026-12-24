"""Predictions guide dispatch only. They can never certify a proof."""
import contextlib
import fcntl
import json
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


@contextlib.contextmanager
def route(home, requested, roots, timeout, auto=False):
    start = time.monotonic()
    tr.emit("resident_queued", target_ids=roots, auto=auto)
    queue = home/'routing.lock'
    while True:
        if timeout and time.monotonic()-start > timeout:
            raise subprocess.TimeoutExpired("resident queue", timeout)
        chosen = None
        with queue.open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            options = []
            for ep,service,folder in residents(home):
                pinned = service.get("pinned", {})
                if any(k in pinned and (k in roots or pinned[k]!=v) for k,v in requested.items()):
                    continue
                state = load(folder/'cost.json')
                estimate = prediction(state,requested,roots,time.time())
                if health.locked(folder/'client.lock'):
                    estimate['score'] = estimate['load_s']+max(1,estimate['wait_s'])
                options.append((estimate['score'],ep,service,folder,estimate))
            if not options and not auto:
                raise health.ServiceLost("Resident unavailable")
            cold = 12 + 10 * (len(requested)-len(roots))
            best = min(options,default=None)
            if auto and best:
                gate = Path('/run/native-gate')
                slots = health.capacity()
                heap = 10500 if len(requested)>=80 else 5600 if len(requested)>=30 else 3000
                possible = (gate.exists() and any(not health.locked(gate/f'slot-{i}.lock')
                            for i in range(1,slots+1)) and
                            health.admit(gate,slots,health.reservation("cold",heap))[0])
                if possible and cold < best[0]:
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
    with lock:
        state = load(folder/'cost.json')
        tr.emit("checker_route", route='resident', checker_id=folder.name,
                target_ids=roots, queue_s=time.monotonic()-start, **estimate)
        yield ep,service,folder,state,start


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
    return min(choices)[2] if choices else primary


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
