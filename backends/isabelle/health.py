"""Shared checker liveness and memory admission. Locks are leases, not PID guesses."""
import fcntl
import os
from pathlib import Path

GIB = 1 << 30


class ServiceLost(OSError):
    pass


def paused():
    return Path('/run/native-gate/model-paused').exists()


def locked(path):
    try:
        with path.open('r') as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass
    return False


def managed_probe(folder, generation):
    try:
        return bool(generation) and (folder/'managed').read_bytes().strip() == generation.encode()
    except FileNotFoundError:
        return False


def live_probe(folder, generation):
    try:
        if not (generation and locked(folder/'server.lock') and
                (folder/'generation').read_text().strip() == generation):
            return False
        stop = folder/'stop'
        return not stop.exists() or (managed_probe(folder, generation) and
                                     stop.read_bytes() != generation.encode())
    except FileNotFoundError:
        return False


def reservation(service, heap):
    if service == 'resident':
        return 18
    if service and service.startswith('probe'):
        return 7
    if service == 'cold':
        return 18 if heap >= 5600 else 7
    return 1


def snapshot(folder, slots, group):
    limit = group/'memory.max'
    cap = limit.read_text().strip() if limit.exists() else 'max'
    cap = None if cap == 'max' else int(cap)
    used = None
    if cap is not None or (group/'memory.current').exists():
        stats = dict(s.split() for s in (group/'memory.stat').read_text().splitlines())
        used = max(0, int((group/'memory.current').read_text()) - int(stats.get('inactive_file', 0)))
    occupied = []
    active = 0
    for i in range(1, slots+1):
        path = folder/f'slot-{i}.lock'
        if locked(path):
            occupied.append(i)
            active += int(path.read_text().strip() or '18')
    room = None if cap is None else cap - max(used, active*GIB) - 2*GIB
    return dict(occupied=occupied, reserved_gib=active, working_bytes=used, limit_bytes=cap,
                margin_gib=2, headroom_bytes=room)


def fits(stats, requested):
    room = stats['headroom_bytes']
    return room is None or requested*GIB <= room


def admit(folder, slots, requested, group=Path('/sys/fs/cgroup')):
    if requested == 1:
        return True, {}
    stats = snapshot(folder, slots, group)
    return fits(stats, requested), dict(stats, requested_gib=requested)


def capacity():
    path = Path('/run/native-gate/capacity')
    slots = int(path.read_text() if path.exists() else os.getenv('PM_NATIVE_SLOTS', '4'))
    if slots < 1:
        raise ValueError('Invalid slot budget')
    return slots


class CapacityWait(Exception):
    """Scheduling deferral, before any proof was loaded."""
