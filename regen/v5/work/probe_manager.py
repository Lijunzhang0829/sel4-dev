"""Demand leases and generation-scoped retirement for supervised Probe services."""
import fcntl
import os
from pathlib import Path
import subprocess
import time

if __package__:
    from . import health, pmtrace as tr, routing, schedule
else:
    import health, pmtrace as tr, routing, schedule


def enabled():
    return os.getenv('PM_MANAGED_PROBE') == '1'


def first_dispatch(lane, generation):
    """An exclusive handoff can wait briefly for a newly loaded lane's first client."""
    try:
        fresh = time.time() - (lane/'loaded').stat().st_mtime < 2
    except FileNotFoundError:
        return False
    return fresh and routing.load(lane/'forecast.json').get('generation') != generation


def request_rotation(lane):
    generation = routing.generation(lane)
    if (not enabled() or not health.live_probe(lane, generation)
            or not health.managed_probe(lane, generation)):
        raise ValueError('No supervised Probe generation on ' + lane.name)
    schedule.save(lane/'rotate.json', dict(generation=generation))
    tr.emit('probe_rotation_requested', lane=lane.name, checker_id=generation)
    print('Requested idle rotation', lane.name, generation)


def acquire(root, run, ctx, prefix, mode, lane, borrowed):
    """Retain demand while rerouting. Never replay an already dispatched body."""
    kind = {'S': 'waiting', 'W': 'warming', 'L': 'slow'}[mode]
    marker = root/'probe'/(kind+'-'+run)
    pressure = root/'refine/probe-pressure.lock'
    end = time.monotonic() + min(240, schedule.remaining())
    with marker.open('x') as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        try:
            while True:
                lock = borrowed or (lane/'lock').open('a')
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    generation = routing.generation(lane)
                    if (health.live_probe(lane, generation) and routing.probe_loaded(lane, generation)
                            and not (lane/'request').exists()
                            and (not health.locked(pressure) or first_dispatch(lane, generation))):
                        return lane, lock, generation
                lock.close()
                if time.monotonic() >= end or health.paused():
                    raise TimeoutError('Probe unavailable within the queue budget. Check ./pm pool.')
                time.sleep(.1)
                lane, borrowed = routing.probe_dispatch(root, ctx, prefix, mode == 'L', mode == 'W')
        finally:
            marker.unlink(missing_ok=True)


waiting = routing.probe_demand


def can_add_lane(lane):
    # Every persisted prefix lane must fit beside one Resident at reconstruction.
    # Do not create an extra archive that cannot be replayed after a restart.
    lanes = {p.parent.name for p in lane.parent.glob('probe*/prefixes.json')}
    lanes.update({'probe', lane.name})
    if len(lanes) + 1 > health.capacity():
        return False
    limit = Path('/sys/fs/cgroup/memory.max')
    if not limit.exists() or limit.read_text().strip() == 'max':
        return True
    needed = 2 + health.reservation('resident', 10500) + len(lanes)*health.reservation('probe', 0)
    return int(limit.read_text()) >= needed*health.GIB


def stop(lane, generation, reason, *, idle_only=False):
    """Only this generation may be drained, and never during execution."""
    with (lane/'lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if (not health.live_probe(lane, generation) or not health.managed_probe(lane, generation)
                or (lane/'request').exists() or (reason != 'capacity' and waiting(lane.parent))):
            return False
        if reason == 'capacity':
            if not routing.probe_loaded(lane, generation):
                return False
            if not idle_only and first_dispatch(lane, generation) and waiting(lane.parent):
                return False
            if idle_only and not routing.idle_for_cold(lane, generation):
                return False
        (lane/'stop').write_text(generation)
        tr.emit('managed_probe_stop', lane=lane.name, checker_id=generation, reason=reason, idle_only=idle_only)
        return True


class ProbeManager:
    def __init__(self, home, elastic=None):
        self.home = home
        self.root = home.parent
        self.elastic = elastic
        self.children = {}
        self.retry = {}
        self.seen = {}

    def start(self, lane):
        if (lane in self.children or health.locked(lane/'server.lock')
                or self.retry.get(lane, 0) > time.monotonic()):
            return
        flags = ['--long'] if lane.name == 'probe-long' else []
        self.children[lane] = subprocess.Popen(['./pm', 'probe-server', *flags])
        tr.emit('managed_probe_start', lane=lane.name)

    def sample(self):
        now = time.monotonic()
        for lane, child in list(self.children.items()):
            if child.poll() is not None:
                del self.children[lane]
                if child.returncode:
                    self.retry[lane] = now + 5
                tr.emit('managed_probe_exit', lane=lane.name, returncode=child.returncode)
        demand = waiting(self.root)
        pressure = health.locked(self.home/'probe-pressure.lock')
        idle_only = not pressure and health.locked(self.home/'probe-idle-pressure.lock')
        active = []
        for lane in sorted(self.root.glob('probe*'), reverse=True):
            generation = routing.generation(lane)
            if not health.live_probe(lane, generation):
                self.seen.pop(lane, None)
                continue
            active.append(lane)
            if not health.managed_probe(lane, generation):
                continue
            if self.seen.get(lane, (None,))[0] != generation:
                self.seen[lane] = generation, time.time()
                tr.emit('managed_probe_generation', lane=lane.name, checker_id=generation,
                        adopted=lane not in self.children)
            if pressure or idle_only:
                # Give the gate a chance to admit the waiting check before
                # releasing another lane. Queued clients retain their leases.
                if stop(lane, generation, 'capacity', idle_only=idle_only):
                    return
            elif not demand:
                last = routing.load(lane/'forecast.json').get('last_request', 0)
                if routing.load(lane/'rotate.json').get('generation') == generation:
                    stop(lane, generation, 'rotation')
                elif time.time() - max(last, self.seen[lane][1]) > 120:
                    stop(lane, generation, 'idle')
        if (pressure or health.paused() or schedule.remaining() <= 0
                or schedule.admitted(self.home)):
            return
        if self.elastic:
            self.elastic.sample(self.home, now)
        if not demand:
            return
        primary, slow = self.root/'probe', self.root/'probe-long'
        regular = [lane for lane in active if lane != slow]
        if not regular or (routing.probe_policy() == 'A' and primary not in regular):
            if (demand != {'slow'} or slow not in active) and routing.pool(self.home)['can_probe']:
                self.start(primary)
        elif ('slow' in demand and slow not in active and can_add_lane(slow)
              and all(health.locked(lane/'lock') for lane in regular)
              and not any((self.home/'resident-demands').glob('*.json'))
              and routing.pool(self.home)['can_probe']):
            self.start(slow)

    def run(self):
        with (self.home/'probe-manager.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            while schedule.remaining() > 0:
                try:
                    self.sample()
                except (OSError, ValueError) as exc:
                    tr.emit('probe_manager_error', reason=type(exc).__name__)
                time.sleep(.5)
