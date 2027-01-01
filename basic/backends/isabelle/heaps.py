"""Bound retained PM_Warm images. Never remove receipts or proof sources."""
import contextlib
import fcntl
import json
import os
import re
import time

if __package__:
    from . import pmtrace as tr
else:
    import pmtrace as tr


def policy(expected):
    count = int(os.getenv('PM_HEAP_MAX_COUNT', '3'))
    size = int(float(os.getenv('PM_HEAP_MAX_GIB', '8')) * 2**30)
    minimum = int(os.getenv('PM_HEAP_MIN_REUSE', '3'))
    if min(count, size, minimum) < 1 or expected < minimum:
        raise ValueError(f'Heap disabled or expected reuse below {minimum}')
    return count, size


@contextlib.contextmanager
def lock(path, mode):
    with path.open('a') as stream:
        fcntl.flock(stream, mode)
        yield


@contextlib.contextmanager
def builder(path, deadline):
    """Use the same deadline for builder admission and native execution."""
    with path.open('a') as stream:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Heap builder queue timeout')
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(min(0.1, remaining))
        yield


def lease(runs, run):
    if not re.fullmatch('[a-f0-9]{32}', run):
        raise ValueError('Invalid checkpoint ID')
    return lock(runs/run/'heap.lock', fcntl.LOCK_SH)


def stats(work):
    path = work/'heap-stats.json'
    return json.loads(path.read_bytes()) if path.exists() else {}


def local_object(image, digest=None):
    # Work and log are separate mounts with the same layout on the host.
    if not image.is_symlink() or len(image.parents)<8:
        return False
    target = image.resolve()
    store = image.parents[7]/'log/heap-objects'
    return (target.parent==store and re.fullmatch('[a-f0-9]{64}',target.name)
            and (digest is None or digest==target.name) and target.is_file()
            and not target.stat().st_mode & 0o222)


def retain(image, limits, publish):
    """Called under the builder lock. Pin all victims before unlinking any."""
    count, budget = limits
    work = image.parents[2]
    size = image.stat().st_size
    if size > budget:
        raise ValueError('Heap exceeds byte quota')
    candidates = []
    for other in work.parent.iterdir():
        if other == work or not re.fullmatch('[a-f0-9]{32}', other.name):
            continue
        if other.is_symlink() or (other/'heap').is_symlink():
            continue
        for old in (other/'heap').glob('*/PM_Warm'):
            if old.parent.is_symlink() or (old.is_symlink() and not local_object(old)) or not old.is_file():
                continue
            stat = old.stat()
            size += stat.st_size
            # A builder killed before publication left no usable receipt.
            last = stats(other).get('last_used_ns', stat.st_mtime_ns) if (other/'result.json').exists() else -1
            candidates.append((last, old))
    total = len(candidates) + 1
    with contextlib.ExitStack() as stack:
        victims = []
        for _, old in sorted(candidates):
            if total <= count and size <= budget:
                break
            try:
                stack.enter_context(lock(old.parents[2]/'heap.lock', fcntl.LOCK_EX | fcntl.LOCK_NB))
            except BlockingIOError:
                continue
            victims.append(old)
            total -= 1
            size -= old.stat().st_size
        if total > count or size > budget:
            raise ValueError('Heap quota exhausted by active residents')
        # All victims remain pinned until the replacement is durable.
        # Only seal a newly built, private inode. A continuation never
        # chmods or writes the archived object.
        if image.is_symlink() or image.stat().st_nlink!=1:
            raise ValueError('Expected private heap output')
        image.chmod(0o444)
        with image.open('rb') as stream:
            os.fsync(stream.fileno())
        for directory in (image.parent, image.parent.parent):
            fd = os.open(directory, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        publish()
        for old in victims:
            n = old.stat().st_size
            old.unlink()
            tr.emit('heap_evicted', checkpoint_id=old.parents[2].name, heap_bytes=n)


def hit(work, checker, keys, atomic):
    """Count verified dependency skips. Charge cold loading once per resident per key."""
    with lock(work/'stats.lock', fcntl.LOCK_EX):
        data = stats(work)
        timings = json.loads((work/'result.json').read_bytes()).get('theory_seconds', {})
        seen = data.setdefault('credited', {}).get(checker, [])
        fresh = set(keys).difference(seen)
        delta = sum(timings.get(k, 0) for k in fresh)
        data['credited'][checker] = sorted(set(seen).union(keys))
        data.update(last_used_ns=time.time_ns(), hits=data.get('hits', 0)+1,
                    estimated_saved_s=data.get('estimated_saved_s', 0)+delta)
        atomic(work/'heap-stats.json', data)
        tr.emit('heap_hit', checkpoint_id=work.name, checker_id=checker,
                reused=sorted(keys), hits=data['hits'], estimated_delta_s=delta,
                untimed=sorted(fresh.difference(timings)), estimated_saved_s=data['estimated_saved_s'])
