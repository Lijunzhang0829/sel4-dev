"""Shared checker liveness and memory admission. Locks are leases, not PID guesses."""
import fcntl
import os
from pathlib import Path

GIB = 1 << 30


class ServiceLost(OSError):
    pass


def locked(path):
    try:
        with path.open('r') as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass
    return False


def live_probe(folder, generation):
    try:
        return (bool(generation) and locked(folder/'server.lock') and
                (folder/'generation').read_text().strip() == generation and
                not (folder/'stop').exists())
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


def admit(folder, slots, requested, group=Path('/sys/fs/cgroup')):
    # Caller holds the admission lock until publishing its own slot reservation.
    if requested == 1:  # version probes do not start a prover
        return True, {}
    limit = group/'memory.max'
    if not limit.exists() or limit.read_text().strip() == 'max':
        return True, {}
    cap = int(limit.read_text())
    used = int((group/'memory.current').read_text())
    stats = dict(s.split() for s in (group/'memory.stat').read_text().splitlines())
    used -= int(stats.get('inactive_file', 0))
    active = 0
    for i in range(1, slots+1):
        path = folder/f'slot-{i}.lock'
        if locked(path):
            active += int(path.read_text().strip() or '18')
    # Charge the larger of outstanding predicted peaks and current working set.
    # A 2 GiB margin covers CLI, JVM overhead and sampling lag.
    room = cap - max(used, active*GIB) - 2*GIB
    return requested*GIB <= room, dict(working_bytes=used, reserved_gib=active,
                                      requested_gib=requested, limit_bytes=cap)


def capacity():
    path = Path('/run/native-gate/capacity')
    slots = int(path.read_text() if path.exists() else os.getenv('PM_NATIVE_SLOTS', '4'))
    if slots < 1:
        raise ValueError('Invalid slot budget')
    return slots
