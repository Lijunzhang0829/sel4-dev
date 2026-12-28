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
    active = nonprobe = 0
    for i in range(1, slots+1):
        path = folder/f'slot-{i}.lock'
        if locked(path):
            size = int(path.read_text().strip() or '18')
            active += size
            if size != reservation("probe", 0):
                nonprobe += size
    # Charge the larger of outstanding predicted peaks and current working set.
    # A 2 GiB margin covers CLI, JVM overhead and sampling lag.
    room = cap - max(used, active*GIB) - 2*GIB
    # Lower bound, even if every 7 GiB slot belonged to an idle Probe.
    return requested*GIB <= room, dict(working_bytes=used, reserved_gib=active,
                                      requested_gib=requested, limit_bytes=cap,
                                      probe_release_feasible=(nonprobe + requested + 2)*GIB <= cap)


def capacity():
    path = Path('/run/native-gate/capacity')
    slots = int(path.read_text() if path.exists() else os.getenv('PM_NATIVE_SLOTS', '4'))
    if slots < 1:
        raise ValueError('Invalid slot budget')
    return slots


class CapacityWait(Exception):
    """Scheduling deferral, before any proof was loaded."""


def release_excess_probe(root, slots, limit_bytes, requested):
    """Release at most one idle exploration lane when probes alone prevent admission."""
    keep = max(0, min(slots-1, (limit_bytes // GIB - 2 - requested)//7))
    lanes = []
    for folder in sorted(root.glob("probe*"),reverse=True):
        try:
            generation = (folder/"generation").read_text().strip()
        except FileNotFoundError:
            continue
        if live_probe(folder,generation):
            lanes.append((folder,generation))
    if len(lanes)<=keep:
        return None
    for folder,generation in lanes:
        if keep and folder.name=="probe":
            continue
        with (folder/"lock").open("a") as guard:
            try:
                fcntl.flock(guard,fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            if (live_probe(folder,generation) and not managed_probe(folder, generation)
                    and not (folder/"request").exists()):
                (folder/"stop").touch()
                return folder.name
    return None
