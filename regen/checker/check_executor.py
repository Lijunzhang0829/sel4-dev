"""Local durable task executor and bounded, exclusive native resource leases.

Tasks produce results; the theory controller remains responsible for acceptance.
No result is trusted as proof merely because its task completed.
"""
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from copy import deepcopy
from functools import wraps
import errno
import json
import fcntl
import math
import os
from pathlib import Path
import stat
import subprocess
import threading
import time
from uuid import uuid4

from regen.checker.check_tasks import CURRENT_TASK, Cancellation, CheckCancelled, TERMINAL, check_cancelled
from regen.checker._runtime_io import digest, durable

CURRENT_RESOURCES = ContextVar('regen_native_resources', default=None)
WAIT_DISPATCH = ContextVar('regen_wait_dispatch', default=None)
_LEASE = ContextVar('regen_native_lease', default=None)


# A submitted task inherits contextvars but does not block its caller.
# Only time synchronous work on the physical RPC thread.
_wait_observer = threading.local()


@contextmanager
def observe_native_wait(tracker):
    previous = getattr(_wait_observer, 'tracker', nullcontext)
    _wait_observer.tracker = tracker
    try:
        yield
    finally:
        _wait_observer.tracker = previous


def _native_wait():
    return getattr(_wait_observer, 'tracker', nullcontext)()


def _raise_cleanup_errors(errors):
    if errors:
        for error in errors[1:]:
            errors[0].add_note(f'Additional cleanup failure: {type(error).__name__}: {error}')
        raise errors[0]


def shared_host_binding(lock_dir=None, slots=1, cleanup_timeout=30):
    """Canonical opt-in policy for frozen launch records and resource owners."""
    if lock_dir is None:
        if slots != 1 or cleanup_timeout != 30:
            raise ValueError('shared host slot options require a lock directory')
        return {}
    path = Path(lock_dir)
    if not path.is_absolute() or path.is_symlink():
        raise ValueError('shared host lock directory must be absolute and not a symlink')
    if type(slots) is not int or slots < 1:
        raise ValueError('shared host slots must be a positive integer')
    if (type(cleanup_timeout) not in (int, float) or not math.isfinite(cleanup_timeout)
            or cleanup_timeout <= 0):
        raise ValueError('shared host cleanup timeout must be positive and finite')
    return {'shared_host_lock_dir': str(path.resolve()), 'shared_host_slots': slots,
            'shared_host_cleanup_timeout': cleanup_timeout}


class _SharedHostSlots:
    """Opt-in host-wide native admission using crash-released file locks.

    All participants must mount the same local lock directory and agree on its
    slot count. Lock descriptors are private to a lease and close on exec, so a
    dead controller cannot leave a permanently occupied slot.
    """

    def __init__(self, directory, slots):
        path = Path(directory)
        if not path.is_absolute():
            raise ValueError('shared host lock directory must be absolute')
        if type(slots) is not int or slots < 1:
            raise ValueError('shared host slots must be a positive integer')
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            directory_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as error:
            raise ValueError('shared host lock directory must be a real directory, not a symlink') from error
        directory_stat = os.fstat(directory_fd)
        os.close(directory_fd)
        if directory_stat.st_uid != os.geteuid() or directory_stat.st_mode & 0o022:
            raise ValueError('shared host lock directory must be owned by this user and not group/world writable')
        self.directory = path.resolve()
        self.slots = slots
        policy_path = self.directory / 'policy.json'
        policy = {'schema_version': 1, 'shared_host_slots': slots}
        # The gate protects initial creation and comparison, including two
        # experiments starting on an empty directory at the same instant.
        with self._open_file('policy.lock') as gate:
            fcntl.flock(gate.fileno(), fcntl.LOCK_EX)
            try:
                try:
                    with self._open_file('policy.json', create=False) as existing:
                        existing.seek(0)
                        saved = json.loads(existing.read())
                except FileNotFoundError:
                    durable(policy_path, policy)
                else:
                    if saved != policy:
                        raise ValueError('shared host slot policy mismatch; use a new lock directory')
            finally:
                fcntl.flock(gate.fileno(), fcntl.LOCK_UN)

    def _open_file(self, name, *, create=True):
        flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
        if create:
            flags |= os.O_CREAT
        try:
            fd = os.open(self.directory / name, flags, 0o600)
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise ValueError(f'unsafe shared host lock file: {name}') from error
            raise
        metadata = os.fstat(fd)
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o022 or metadata.st_nlink != 1):
            os.close(fd)
            raise ValueError(f'unsafe shared host lock file: {name}')
        return os.fdopen(fd, 'a+b')

    def acquire(self, *, cancellable=True, timeout=None):
        queued = time.monotonic()
        deadline = None if timeout is None else queued + timeout
        while True:
            if cancellable:
                check_cancelled()
                from regen.checker.check_protocol import remaining as check_remaining
                check_remaining()
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError('shared host native slot acquisition timed out; cleanup can be retried')
            for slot in range(self.slots):
                stream = self._open_file(f'slot-{slot:04d}.lock')
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as error:
                    stream.close()
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                        raise
                else:
                    if cancellable:
                        try:
                            check_cancelled()
                        except BaseException:
                            stream.close()
                            raise
                    return stream, slot, time.monotonic() - queued
            remaining = None if deadline is None else deadline - time.monotonic()
            time.sleep(.1 if remaining is None else min(.1, max(0., remaining)))


class NativeResources:
    def __init__(self, slots=1, threads=4, resident_limit=2, *,
                 cpus=4, memory_mb=16384, pids_limit=1024,
                 provider_build_timeout=1800, build_ml_heap_mb=None,
                 shared_host_lock_dir=None, shared_host_slots=1,
                 shared_host_cleanup_timeout=30, native_memory_units=None):
        if any(type(v) is not int or v < 1 for v in (slots, threads, resident_limit)) or resident_limit < slots:
            raise ValueError('positive native slots/threads required; resident_limit must cover slots')
        self.policy = dict(native_slots=slots, threads=threads, resident_limit=resident_limit)
        # Relative admission weights cover concurrent active jobs in this pool.
        # Idle processes are bounded separately by resident_limit and Docker.
        if native_memory_units is not None:
            if type(native_memory_units) is not int or native_memory_units < 1:
                raise ValueError('native_memory_units must be a positive integer')
            self.policy['native_memory_units'] = native_memory_units
        self.active_memory_units = 0
        if (type(cpus) not in (int, float) or not math.isfinite(cpus) or cpus <= 0
                or any(type(v) is not int or v < 1 for v in (memory_mb, pids_limit))):
            raise ValueError('positive finite native CPU/memory/PID limits required')
        self.policy.update(cpus=cpus, memory_mb=memory_mb, pids_limit=pids_limit)
        if (type(provider_build_timeout) not in (int, float)
                or not math.isfinite(provider_build_timeout) or provider_build_timeout <= 0):
            raise ValueError('positive finite provider build timeout required')
        heap = memory_mb * 3 // 4 if build_ml_heap_mb is None else build_ml_heap_mb
        if type(heap) is not int or not 0 < heap <= memory_mb * 3 // 4:
            raise ValueError('build ML heap must be positive and leave at least 25% container headroom')
        self.policy.update(provider_build_timeout=provider_build_timeout,
                           build_ml_heap_mb=heap,
                           build_java_heap_mb=max(1, min(2048, memory_mb // 8)))
        self.shared_host = None
        if shared_host_lock_dir is not None:
            if (type(shared_host_cleanup_timeout) not in (int, float)
                    or not math.isfinite(shared_host_cleanup_timeout)
                    or shared_host_cleanup_timeout <= 0):
                raise ValueError('shared host cleanup timeout must be positive and finite')
            self.shared_host = _SharedHostSlots(shared_host_lock_dir, shared_host_slots)
            # Retain this launch binding for existing frozen policies. Owned
            # worker close no longer queues for the host's active native slot.
            self.policy.update(shared_host_lock_dir=str(self.shared_host.directory),
                               shared_host_slots=shared_host_slots,
                               shared_host_cleanup_timeout=shared_host_cleanup_timeout)
        elif shared_host_slots != 1:
            raise ValueError('shared_host_slots requires shared_host_lock_dir')
        self.condition = threading.Condition()
        self.queue = deque()
        self.active = set()
        self.residents = OrderedDict()
        self.evicting = set()
        self.closed = False
        self.close_lock = threading.Lock()
        self.metrics = []
        self.peak_active = 0

    @contextmanager
    def lease(self, checker, *, memory_units=1):
        if type(memory_units) is not int or memory_units < 1:
            raise ValueError('memory_units must be a positive integer')
        key = id(checker)
        # The outer native operation owns all resources, even if it delegates
        # to another checker method. Never upgrade a held lease while waiting.
        if _LEASE.get() == (id(self), key, threading.get_ident()):
            check_cancelled()
            yield
            return
        with _native_wait(), self._acquire(checker, key, memory_units):
            yield

    @contextmanager
    def _acquire(self, checker, key, memory_units):
        capacity = self.policy.get('native_memory_units')
        if capacity is not None:
            # An oversized job can still make progress by running alone.
            memory_units = min(memory_units, capacity)
        ticket = object()
        queued = time.monotonic()
        from regen.checker._runtime_io import emit_event
        emit_event('native_queued', checker=str(getattr(checker,'work_dir',key)))
        admitted = False
        victim = None
        inserted_resident = False
        host_slot = None
        host_slot_index = None
        host_queue_seconds = 0.
        try:
            with self.condition:
                self.queue.append(ticket)
                while True:
                    check_cancelled()
                    from regen.checker.check_protocol import remaining
                    remaining()
                    if self.closed:
                        raise RuntimeError('native pool is closed')
                    if (self.queue[0] is ticket and len(self.active) < self.policy['native_slots']
                            and (capacity is None or self.active_memory_units + memory_units <= capacity)
                            and key not in self.active and key not in self.evicting):
                        if key in self.residents or len(self.residents) < self.policy['resident_limit']:
                            break
                        victim = next((k for k in self.residents
                                       if k not in self.active and k not in self.evicting), None)
                        if victim is not None:
                            break
                    self.condition.wait(.1)
                self.queue.popleft()
                self.active.add(key)
                self.active_memory_units += memory_units
                admitted = True
                self.peak_active = max(self.peak_active,len(self.active))
                if victim is not None:
                    # Keep the victim resident until close succeeds, reserving
                    # its capacity for this replacement without holding the lock.
                    self.evicting.add(victim)
                    old_checker = self.residents[victim]
                else:
                    inserted_resident = key not in self.residents
                    self.residents[key] = checker
                    self.residents.move_to_end(key)
                self.condition.notify_all()
            if self.shared_host is not None:
                host_slot, host_slot_index, host_queue_seconds = self.shared_host.acquire()
            if victim is not None:
                old_checker.close_prefix()
                with self.condition:
                    del self.residents[victim]
                    self.evicting.remove(victim)
                    check_cancelled()
                    self.residents[key] = checker
                    self.condition.notify_all()
        except BaseException:
            with self.condition:
                if ticket in self.queue:
                    self.queue.remove(ticket)
                self.evicting.discard(victim)
                if admitted:
                    self.active.discard(key)
                    self.active_memory_units -= memory_units
                if inserted_resident:
                    self.residents.pop(key, None)
                self.condition.notify_all()
            if host_slot is not None:
                host_slot.close()
            raise
        lease = _LEASE.set((id(self), key, threading.get_ident()))
        started = time.monotonic()
        try:
            from regen.checker._runtime_io import emit_event
            emit_event('native_slot_acquired', checker=str(getattr(checker, 'work_dir', key)),
                       memory_units=memory_units,
                       queue_seconds=round(started-queued,3),
                       host_queue_seconds=round(host_queue_seconds,3), host_slot=host_slot_index)
            yield
            check_cancelled()
        finally:
            _LEASE.reset(lease)
            try:
                with self.condition:
                    self.active.remove(key)
                    self.active_memory_units -= memory_units
                    self.metrics.append({'checker':str(getattr(checker,'work_dir',key)),
                        'memory_units':memory_units,
                        'queue_seconds':started-queued,'host_queue_seconds':host_queue_seconds,
                        'host_slot':host_slot_index,'execution_seconds':time.monotonic()-started})
                    self.condition.notify_all()
                emit_event('native_slot_released', elapsed_seconds=round(time.monotonic()-started, 3))
            finally:
                if host_slot is not None:
                    host_slot.close()

    def close(self):
        with self.close_lock:
            with self.condition:
                if self.active or self.evicting:
                    raise RuntimeError('cannot close native pool while checks are active')
                self.closed = True
                residents = list(self.residents.items())
                self.condition.notify_all()
            errors = []
            for key, checker in residents:
                try:
                    # This closes only workers owned by this checker. It frees
                    # native capacity and does not perform a proof check, so it
                    # must not wait behind another process's active native slot.
                    checker.close_prefix()
                except BaseException as error:
                    errors.append(error)
                else:
                    with self.condition:
                        del self.residents[key]
            _raise_cleanup_errors(errors)


def native_operation(function=None, *, on_timeout=None, memory_units=1):
    def decorate(fn):
        @wraps(fn)
        def call(checker, *args, **kwargs):
            from regen.checker.check_protocol import (enabled, total_call, remaining,
                CheckDeadlineExceeded, queued_timeout, limit)
            resources = CURRENT_RESOURCES.get()
            check_cancelled()
            if not enabled(checker):
                if resources is None:
                    return fn(checker, *args, **kwargs)
                with resources.lease(checker, memory_units=memory_units):
                    return fn(checker, *args, **kwargs)
            seconds = limit(checker, kwargs.get('timeout'))
            with total_call(checker, seconds):
                entered = False
                try:
                    if resources is None:
                        remaining(); entered = True
                        return fn(checker, *args, **kwargs)
                    with resources.lease(checker, memory_units=memory_units):
                        remaining(); entered = True
                        return fn(checker, *args, **kwargs)
                except CheckDeadlineExceeded:
                    timeout_result = queued_timeout(
                        checker, args[0] if args else None, seconds, before_admission=not entered)
                    if on_timeout is not None:
                        return on_timeout(timeout_result, checker, *args, **kwargs)
                    return timeout_result
        return call
    if function is not None:
        return decorate(function)
    return decorate


def native_run(command, *, timeout, **kwargs):
    from regen.checker.native_container import owner_command
    with owner_command(command) as owned:
        return _native_run(owned, timeout=timeout, **kwargs)


def _native_run(command, *, timeout, progress_deadline=None, **kwargs):
    """Only task-owned subprocesses are cancelled; old synchronous callers work unchanged."""
    token = CURRENT_TASK.get()
    if token is None and progress_deadline is None:
        return subprocess.run(command, timeout=timeout, **kwargs)
    if token is None:
        token = Cancellation()
    token.check()
    # Existing callers use capture_output/text only; retain CompletedProcess API.
    options = dict(kwargs)
    if options.pop('capture_output', False):
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with token.lock:
        token.check()
        process = subprocess.Popen(command, **options)
    started = time.monotonic()
    deadline = timeout
    partial = None
    try:
        while True:
            token.check()
            elapsed = time.monotonic() - started
            if progress_deadline is not None:
                deadline = min(timeout, progress_deadline(elapsed))
            remaining = deadline - elapsed
            if remaining <= 0:
                if partial is not None:
                    partial.timeout = deadline
                    raise partial
                raise subprocess.TimeoutExpired(command, deadline)
            try:
                stdout, stderr = process.communicate(timeout=min(.2, remaining))
                token.check()
                return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            except subprocess.TimeoutExpired as exc:
                # communicate() retains the partial output across polls. Keep
                # the latest snapshot for a deadline reached between polls.
                partial = exc
    except BaseException:
        if '--name' in command:
            try:
                subprocess.run(['docker','rm','-f',command[command.index('--name')+1]],
                               capture_output=True, timeout=30)
            except (OSError, subprocess.SubprocessError):
                pass
        if process.poll() is None:
            process.kill()
        process.communicate()
        raise


class CheckExecutor:
    """One owner per directory; completed results survive process restarts.

    Interrupted jobs are not silently dispatched again. The caller must inspect
    accepted journals and explicitly submit a new task if work remains.
    """
    def __init__(self, directory, *, workers=4):
        self.worker_capacity = workers
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)
        self.owner_file = (self.root/'executor.lock').open('a+')
        try:
            fcntl.flock(self.owner_file.fileno(),fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.owner_file.close()
            raise RuntimeError('another executor owns this task directory')
        self.lock = threading.RLock()
        self.condition = threading.Condition(self.lock)
        self.close_lock = threading.Lock()
        self.shutdown_complete = False
        try:
            self.records, self.tokens, self.futures, self.owners = {}, {}, {}, {}
            self.closed = False
            for path in self.root.glob('*/task.json'):
                record = json.loads(path.read_text())
                if record['status'] not in TERMINAL:
                    receipt_path = path.parent/'completion.json'
                    if receipt_path.is_file():
                        receipt = json.loads(receipt_path.read_text())
                        result = json.loads((path.parent/'result.json').read_text())
                        if receipt.get('identity_hash')!=record.get('identity_hash') or receipt.get('result_sha256')!=digest(result):
                            raise ValueError('recovered result binding mismatch')
                        record.update(status='completed',result_sha256=receipt['result_sha256'],finished_at=receipt['finished_at'])
                    else:
                        record.update(status='interrupted', diagnostic='executor restarted; inspect journal before retry')
                    durable(path, record)
                self.records[record['task_id']] = record
            self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='check-task')
        except BaseException:
            self.owner_file.close()
            raise

    def _save(self, record):
        owner = record.get('owner')
        if record['status'] in TERMINAL and owner is not None and self.owners.get(owner)==record['task_id']:
            del self.owners[owner]
        try:
            durable(self.root/record['task_id']/'task.json', record)
        finally:
            self.condition.notify_all()

    def submit(self, *, kind, theory, binding, request, execute, owner=None, task_id=None, inline=False):
        if inline and (kind != 'action' or owner is not None):
            raise ValueError('inline tasks must be owner-free read actions')
        if kind not in {'proof_batch','statement','symbol','seal','action','preflight','integration','sketch','refutation'}:
            raise ValueError('unknown check task kind')
        task_id = task_id or uuid4().hex
        if not isinstance(task_id, str) or not task_id or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_' for c in task_id):
            raise ValueError('invalid task identity')
        identity = dict(kind=kind, theory=theory, binding=deepcopy(binding), request=deepcopy(request))
        with self.lock:
            if self.closed:
                raise RuntimeError('check executor is closed')
            if task_id in self.records:
                if self.records[task_id]['identity_hash'] != digest(identity):
                    raise ValueError('task identity reused with different input')
                return self.get(task_id)
            if owner is not None and owner in self.owners:
                raise ValueError('a proof action is already in flight for this theory')
            sequence = max((row.get('submission_sequence',0) for row in self.records.values()),default=0)+1
            record = dict(task_id=task_id, submission_sequence=sequence, **identity, identity_hash=digest(identity), status='queued',
                          submitted_at=time.time(), owner=owner)
            self.records[task_id] = record
            self.tokens[task_id] = Cancellation()
            if owner is not None:
                self.owners[owner] = task_id
            try:
                self._save(record)
                context = copy_context()
                if not inline:
                    self.futures[task_id] = self.pool.submit(context.run, self._run, task_id, execute)
            except BaseException as error:
                # A failed write or dispatch must not strand the theory owner.
                # Retain the terminal identity so retrying this ID cannot run it.
                self.tokens[task_id].cancel()
                record.update(status='error', finished_at=time.time(),
                              error_type=type(error).__name__, diagnostic=f'submission failed: {error}')
                try:
                    self._save(record)
                except BaseException as save_error:
                    error.add_note(f'Could not persist submission failure: {save_error}')
                raise
        if inline:
            self._run(task_id, execute)
        return self.get(task_id)

    def _run(self, task_id, execute):
        token = self.tokens[task_id]
        marker = CURRENT_TASK.set(token)
        try:
            with self.lock:
                record = self.records[task_id]
                token.check()
                record.update(status='running', started_at=time.time())
                self._save(record)
            result = execute(self.root/task_id)
            with token.acceptance():
                durable(self.root/task_id/'result.json', result, immutable=True)
                durable(self.root/task_id/'completion.json',{'identity_hash':record['identity_hash'],
                    'result_sha256':digest(result),'finished_at':time.time()},immutable=True)
                with self.lock:
                    record.update(status='completed', finished_at=time.time(), result_sha256=digest(result))
                    self._save(record)
        except CheckCancelled as error:
            with self.lock:
                self.records[task_id].update(status='cancelled', finished_at=time.time(), diagnostic=str(error))
                self._save(self.records[task_id])
        except BaseException as error:
            with self.lock:
                self.records[task_id].update(status='error', finished_at=time.time(),
                    error_type=type(error).__name__, diagnostic=str(error))
                from regen.checker.check_tasks import RecoverableNativePreparationError
                if isinstance(error, RecoverableNativePreparationError):
                    self.records[task_id]['native_recovery'] = error.record()
                self._save(self.records[task_id])
        finally:
            CURRENT_TASK.reset(marker)
            with self.lock:
                owner = self.records[task_id].get('owner')
                if owner is not None and self.owners.get(owner) == task_id:
                    del self.owners[owner]
                self.condition.notify_all()

    def get(self, task_id):
        with self.lock:
            record = deepcopy(self.records[task_id])
            if record['status'] == 'completed':
                result = json.loads((self.root/task_id/'result.json').read_text())
                if digest(result) != record['result_sha256']:
                    raise ValueError('check result content changed')
                record['result'] = result
            return record

    def wait(self, task_ids, *, timeout=30):
        if not task_ids or len(set(task_ids)) != len(task_ids) or not 0 <= timeout <= 60:
            raise ValueError('distinct task IDs and wait timeout between 0 and 60 required')
        deadline = time.monotonic()+timeout
        with self.condition:
            while True:
                results = [self.get(key) for key in task_ids]
                if any(row['status'] in TERMINAL for row in results) or time.monotonic() >= deadline:
                    return results
                with _native_wait():
                    self.condition.wait(deadline-time.monotonic())

    def wait_until_result(self, task_ids, *, check_active):
        """Wait for a terminal task without turning heartbeats into model replies.

        The owner checks session cancellation/budget interruption on each wake.
        Native operation deadlines remain owned by the task, not this wait.
        """
        if not task_ids or len(set(task_ids)) != len(task_ids):
            raise ValueError('distinct nonempty task IDs required')
        while True:
            check_active()
            with self.condition:
                results = [self.get(key) for key in task_ids]
                if any(row['status'] in TERMINAL for row in results):
                    return results
                self.condition.wait(1.0)
            # A read may itself consult the executor. Never dispatch while
            # holding its condition or while a native writer needs the lock.
            dispatch = WAIT_DISPATCH.get()
            if dispatch is not None:
                dispatch()

    def cancel(self, task_id):
        # Do not hold executor lock while waiting for the commit guard.
        with self.lock:
            record = self.get(task_id)
            if record['status'] in TERMINAL:
                return record
            token = self.tokens.get(task_id)
        allowed = token.cancel() if token is not None else True
        with self.lock:
            future = self.futures.get(task_id)
            row = self.records[task_id]
            if allowed and row['status'] not in TERMINAL and (future is None or future.cancel()):
                row.update(status='cancelled',finished_at=time.time(),diagnostic='cancelled before dispatch')
                owner = row.get('owner')
                if owner is not None and self.owners.get(owner)==task_id:
                    del self.owners[owner]
                self._save(row)
        result = self.get(task_id)
        result['cancellation_requested'] = allowed
        return result

    def close(self):
        with self.close_lock:
            if self.shutdown_complete:
                return
            errors = []
            with self.lock:
                self.closed = True
                pending = [key for key,row in self.records.items() if row['status'] not in TERMINAL]
            try:
                for key in pending:
                    try:
                        self.cancel(key)
                    except BaseException as error:
                        errors.append(error)
            finally:
                try:
                    self.pool.shutdown(wait=True)
                except BaseException as error:
                    errors.append(error)
                else:
                    # A failed join does not prove the writers have stopped.
                    # Retain directory ownership and allow close() to retry.
                    self.owner_file.close()
                    self.shutdown_complete = True
            _raise_cleanup_errors(errors)
