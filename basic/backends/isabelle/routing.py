"""Acquire the requested service only. No fallback, ranking or service creation."""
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


def generation(path):
    try:
        return (path/'generation').read_text().strip()
    except FileNotFoundError:
        return None

def probe_path(root, lane, long):
    if not 1 <= lane <= health.capacity():
        raise ValueError("Probe lane outside slot budget")
    return root / ("probe-long" if long else "probe" if lane == 1 else f"probe-{lane}")


@contextlib.contextmanager
def route(home, requested, roots, timeout, lane):
    start = time.monotonic()
    ep = endpoint(home, lane)
    tr.emit("resident_queued", target_ids=roots, lane=lane)
    service, folder = next(((s, d) for e, s, d in residents(home) if e == ep), (None, None))
    if service is None:
        raise health.ServiceLost("Resident unavailable")
    pinned = service.get("pinned", {})
    if any(k in pinned and (k in roots or pinned[k] != v) for k, v in requested.items()):
        raise health.ServiceLost("Resident checkpoint incompatible")
    with (folder/'client.lock').open('a') as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if timeout and time.monotonic() - start >= timeout:
                    raise subprocess.TimeoutExpired("resident queue", timeout)
                time.sleep(.1)
        if not any(e == ep and s == service for e, s, _ in residents(home)):
            raise health.ServiceLost("Resident stopped or changed")
        tr.emit("checker_route", route="resident", checker_id=folder.name,
                target_ids=roots, queue_s=time.monotonic()-start)
        yield ep, service, folder, load(folder/'cost.json'), start


def stop(root, kind, lane):
    home = root/'refine'
    if kind == 'resident':
        ep = endpoint(home, lane)
        folder = next((d for e, _, d in residents(home) if e == ep), None)
        if folder is None:
            raise ValueError("Resident unavailable")
        lease = folder/'client.lock'
    else:
        folder = probe_path(root, lane, kind == 'probe-long')
        lease = folder/'lock'
    with lease.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Busy service, try again when idle") from None
        if kind == 'resident':
            if not any(e == ep and d == folder for e, _, d in residents(home)):
                raise ValueError("Resident changed")
        elif not health.live_probe(folder, generation(folder)) or (folder/'request').exists():
            raise ValueError("Probe unavailable or busy")
        (folder/'stop').touch()
        print("Stop requested", folder.name)


def resources(root, gate=Path('/run/native-gate'), group=Path('/sys/fs/cgroup')):
    slots = health.capacity()
    stats = health.snapshot(gate, slots, group)
    free = slots - len(stats['occupied'])
    probes = [d for d in root.glob('probe*') if health.live_probe(d, generation(d))]
    services = list(residents(root/'refine'))
    options = {}
    for key, service, heap in [('probe','probe',0), ('resident','resident',0),
                               ('cold_small','cold',5599), ('cold_large','cold',5600)]:
        size = health.reservation(service, heap)
        options[key] = dict(reserve_gib=size, fits_now=free > 0 and health.fits(stats, size))
    return dict(capacity=load(gate/'resources.json'), slots=slots, free=free, **stats,
                probes=[dict(name=d.name,busy=health.locked(d/'lock')) for d in sorted(probes)],
                residents=[dict(lane=s['lane'], busy=health.locked(d/'client.lock'))
                           for _,s,d in services], requests=options)
