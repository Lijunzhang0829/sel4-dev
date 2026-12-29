"""Build decisions and generation-scoped draining shared by both resident owners."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import time
import uuid

if __package__:
    from . import health, pmtrace as tr, routing
else:
    import health, pmtrace as tr, routing


def enabled():
    return os.getenv('PM_SCHEDULER', 'baseline') == 'adaptive'


def elapsed():
    origin = float(os.getenv('PM_ACTIVE_ORIGIN', '0'))
    return max(0, time.monotonic() - origin) if origin else time.time()


def remaining():
    return float(os.getenv('PM_ACTIVE_UNTIL', 'inf')) - time.monotonic()


def save(path, data):
    tmp = path.with_suffix('.'+uuid.uuid4().hex)
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def admitted(home):
    # The mutex alone never authorizes eviction. The unique second lease
    # expires on exit, including SIGKILL before the finally block.
    record = routing.load(home/'build_admitted.json')
    token = record.get('generation','')
    if (len(token)==32 and token.isalnum() and health.locked(home/'build.lock')
            and health.locked(home/('build-'+token+'.lease'))):
        return record
    return {}


def decision(selected, total, prior, published_at, recovery, live, now, budget, estimate):
    if not selected or len(selected)>=total:
        return None
    if budget < estimate:
        return 'insufficient_budget'
    if (recovery and recovery.get('verified') and 0 <= now-recovery['active_elapsed'] < 5400
            and recovery['versions'].items() <= live.items()
            and len(selected)-len(recovery['versions']) < 40):
        return 'recent_reconstruction'
    if not prior:
        return None
    if published_at is not None and 0 <= now-published_at < 5400:
        return 'recent_compatible_snapshot'
    if live and published_at is not None and 0 <= now-published_at < 10800 and len(selected)-len(prior) < 40:
        return 'small_increment'
    return None


def evaluate(inv, periodic):
    home = inv.home
    selected = inv.selected()
    prior, at, duration = {}, None, 0
    if inv.built.is_symlink():
        folder = inv.built.resolve().parent
        prior = routing.load(folder/'manifest.json').get('inputs',{})
        receipt = routing.load(folder/'result.json')
        if not prior.items() <= selected.items() or receipt.get('status')!='passed':
            prior = {}
        else:
            stamp = routing.load(home/'published-clock.json')
            if stamp.get('run')==folder.name:
                at = stamp['active_elapsed']
            duration = receipt.get('seconds',0)
    now = elapsed()
    live, recovery = {}, {}
    busy = False
    expected_reload = 0.
    servers = list(routing.residents(home))
    if servers:
        rec = routing.load(home/'reconstruction-clock.json')
        _,_,d = next((s for s in servers if s[2].name==rec.get('resident')),servers[0])
        order = inv.dependency_order(selected,sorted(selected)) if selected else []
        versions = routing.versions(order,selected)
        costs = routing.load(d/'cost.json')
        cached = costs.get('versions',{})
        busy = health.locked(d/'client.lock')
        live = {k:v for k,v in versions.items() if cached.get(k)==v}
        if rec.get('resident')==d.name:
            recovery = rec
        for p in (home/'resident-demands').glob('*.json'):
            providers = routing.load(p).get('providers',{})
            expected_reload = max(expected_reload,sum(costs.get('seconds',{}).get(k,0)
                                  for k,v in providers.items() if live.get(k)==v))
    per_target = duration/len(prior) if prior and duration else 10
    estimate = per_target*(len(selected)+len(inv.by_id))
    reason = None
    if os.getenv('PM_BUILD_PHASE') == 'generation' and (
            not periodic or len(selected) == len(inv.by_id)):
        reason = 'supervisor_validation'
    elif periodic and len(selected)<len(inv.by_id):
        if os.getenv('PM_PERIODIC_BUILD','0') != '1':
            reason = 'periodic_disabled'
        elif enabled():
            reason = decision(selected,len(inv.by_id),prior,at,recovery,live,now,remaining(),estimate)
            if not reason and prior and (busy or expected_reload>duration) and not routing.can_start_cold(len(selected)):
                reason = 'resident_busy' if busy else 'pending_reuse'
        elif prior and time.time()-inv.built.lstat().st_mtime < 5400:
            reason = 'recent_compatible_snapshot'
    fields = dict(selected_coverage=len(selected),published_build_coverage=len(prior),
                  resident_verified_coverage=len(live),selection_hash=tr.fingerprint(selected),
                  active_elapsed=now, estimated_budget_s=estimate, last_published=at,
                  last_reconstruction=recovery.get('active_elapsed'),resident_busy=busy,
                  predicted_reload_s=expected_reload, resident_generation=d.name if servers else None)
    return reason,fields


@contextlib.contextmanager
def build(inv, periodic, full=False):
    home = inv.home
    with (home/'build.lock').open('a') as mutex:
        try:
            fcntl.flock(mutex,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Build already active') from None
        path = home/'build_admitted.json'
        old = routing.load(path)
        path.unlink(missing_ok=True)
        token = old.get('generation','')
        if len(token)==32 and token.isalnum():
            (home/('build-'+token+'.lease')).unlink(missing_ok=True)
        tr.emit('build_requested',periodic=periodic,full=full)
        with inv.lock():
            reason,fields = evaluate(inv,periodic)
        if reason:
            tr.emit('build_deferred',reason=reason,count=fields['published_build_coverage'],
                    reevaluate=('campaign policy' if reason in ('periodic_disabled', 'supervisor_validation')
                                else 'selection, service or budget changed'), **fields)
            print('Deferred partial build:',reason)
            yield False
            return
        token = uuid.uuid4().hex
        lease = home/('build-'+token+'.lease')
        try:
            with lease.open('x') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                with (home/'routing.lock').open('a') as guard:
                    fcntl.flock(guard,fcntl.LOCK_EX)
                    servers = list(routing.residents(home))
                    release = bool(servers and not routing.can_start_cold(len(inv.by_id) if full else fields['selected_coverage']))
                    record = dict(generation=token,pid=os.getpid(),phase='admitted',release=release,
                                  services=[d.name for _,_,d in servers], **fields)
                    save(path,record)
                tr.emit('build_admitted',**record)
                if release:
                    # Only the live builder drains its authorized generations.
                    # The prewarm watcher and manager no longer race to evict.
                    for ep,service,d in servers:
                        with (d/'client.lock').open('a') as client:
                            fcntl.flock(client,fcntl.LOCK_EX)
                            if admitted(home)!=record:
                                raise RuntimeError('Build lease lost')
                            if remaining()<=0:
                                raise ValueError('Build deadline passed')
                            if routing.can_start_cold(len(inv.by_id) if full else fields['selected_coverage']):
                                break
                            if routing.load(ep)==service and health.locked(ep.with_suffix('.lock')):
                                (d/'stop').touch()
                                tr.emit('resident_drain',checker_id=d.name,generation=token)
                record.update(phase='await_gate')
                save(path,record)
                inv.admitted_selection = fields['selection_hash']
                yield True
        finally:
            # Do not let an exclusive Build age a queued job into cold fallback.
            # Write before removing the generation record, even on exceptions.
            if routing.load(path).get('generation') == token:
                try:
                    save(home/'build-ended.json', dict(at=time.time(), generation=token))
                except OSError:
                    pass
            path.unlink(missing_ok=True)
            lease.unlink(missing_ok=True)
            notify(home,'build')
            tr.emit('build_closed',generation=token)


def blocked(home, job):
    """Cheap preflight for queued requests. The routing lease is still authoritative."""
    if job.get('state') != 'queued':
        return False
    intent = admitted(home)
    if intent and (intent['release'] or not list(routing.residents(home))):
        count = job.get('closure_count', 30)
        if not job.get('auto') or count >= 30:
            return 'build'
        return 'build_capacity' if not routing.can_start_cold(count) else False
    reason = job.get('waiting_for')
    if (not job.get('auto') or reason not in ('resident_startup','resident_queue')
            or not health.locked(home/'manager.lock')):
        return False
    count = job.get('closure_count', 0)
    services = list(routing.residents(home))
    if services:
        # Only an unpinned service is compatible without inspecting inputs.
        # Leave all ambiguous cases to route(), including small cold escapes.
        busy = (count >= 30 and any(not s.get('pinned') for _,s,_ in services)
                and all(health.locked(d/'client.lock') for _,_,d in services))
        return 'resident_queue' if busy else False
    demand = routing.load(routing.demand_path(home,job['id']))
    if not demand:
        return False
    started = max(demand.get('first',0), routing.load(home/'build-ended.json').get('at',0))
    return 'resident_startup' if time.time()-started < routing.fallback_delay(count) else False


def wake_key(reason):
    if reason in ('resident_startup','resident_queue'):
        return 'resident'
    if reason in ('build','build_capacity'):
        return 'build'
    return 'gate'


def notify(home, channel):
    """One coalescing ticket per resource. Periodic retries cover missed events."""
    if home.is_dir():
        try:
            save(home/('wake-'+channel+'.json'),dict(ticket=uuid.uuid4().hex, at=time.time()))
        except OSError:
            # Failure to post a hint must not change any native result.
            pass


def claim_ticket(home, job):
    reason = job.get('waiting_for')
    if not reason:
        return False
    channel = wake_key(reason)
    path = home/('wake-'+channel+'.json')
    notice = routing.load(path)
    if notice.get('at',0) <= job.get('started',0):
        return False
    if channel=='build' and admitted(home):
        return False
    if channel=='resident':
        available = False
        for _,service,folder in routing.residents(home):
            if health.locked(folder/'client.lock'):
                continue
            pinned = service.get('pinned',{})
            if pinned:
                entries = routing.load(home/'selected.json')
                entries.update(job['inputs'])
                if set(pinned).intersection(job['inputs']):
                    continue
                if any(k not in entries for k in pinned):
                    continue
                try:
                    ordered = []
                    todo = set(pinned)
                    while todo:
                        ready = {k for k in todo if set(entries[k]['imports'])<=set(ordered)}
                        if not ready:
                            break
                        ordered.extend(sorted(ready))
                        todo -= ready
                    current = routing.versions(ordered,entries)
                except KeyError:
                    continue
                if current != pinned:
                    continue
            available = True
            break
        if not available:
            return False
    if channel=='gate' and not routing.can_start_cold(job.get('closure_count',30)):
        return False
    with (home/'wake.lock').open('a') as guard:
        fcntl.flock(guard,fcntl.LOCK_EX)
        consumed = home/('claimed-'+channel+'.json')
        if routing.load(consumed).get('ticket')==notice['ticket'] or routing.load(path)!=notice:
            return False
        save(consumed,notice)
    tr.emit('job_woken',job_id=job['id'],reason=reason,resource=channel,
            delay_s=max(0,time.time()-notice['at']))
    return True
