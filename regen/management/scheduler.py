"""FIFO with unattempted priority and persistent rate-limit cooldowns."""
from threading import RLock
import time


class Scheduler:
    def __init__(self, journal, workspaces, workers, *, time_fn=time.time):
        self.lock = RLock()
        self.journal = journal
        self.workspaces = workspaces
        self.capacity = workers
        self.time_fn = time_fn
        self.positions = {}
        self.seen = set()
        self.blocked = {}
        self.running = {}
        self.deferred_until = {}
        for event in journal.events:
            kind = event['kind']
            if kind == 'enqueue':
                self.positions[event['theory']] = event['seq']
                self.seen.add(event['key'])
            elif kind in ('worker_rate_limited', 'worker_stall_deferred'):
                retry_at = event.get('retry_at_unix')
                if isinstance(retry_at, (int, float)):
                    self.deferred_until[event['theory']] = float(retry_at)
            elif kind == 'dispatch':
                self.deferred_until.pop(event['theory'], None)
        for ws in workspaces.values():
            self.enqueue(ws)

    def enqueue(self, ws):
        with self.lock:
            if ws.meta['schedule_state'] not in ('unattempted', 'suspended'):
                return
            checkpoint = ws.meta.get('checkpoint') or {}
            key = checkpoint.get('checkpoint_id') or f"{ws.theory_id}:{ws.meta['lease_epoch']}"
            if key not in self.seen:
                event = self.journal.add('enqueue', theory=ws.theory_id, key=key)
                self.positions[ws.theory_id] = event['seq']
                self.seen.add(key)

    def defer(self, theory, retry_at_unix):
        with self.lock:
            self.deferred_until[theory] = float(retry_at_unix)

    def _base_eligible(self, name, status=None):
        ws = self.workspaces[name]
        if status is not None and ws.meta['schedule_state'] != status:
            return False
        if status is None and ws.meta['schedule_state'] not in ('unattempted', 'suspended'):
            return False
        return (
            name not in self.blocked
            and name not in self.running.values()
            and not ws._migration_draining
            and not ws.pending_native_checks_count()
            and bool(ws.package['contracts'])
        )

    def candidates(self, *, include_deferred=False):
        now = self.time_fn()
        for status in ('unattempted', 'suspended'):
            for name in sorted(self.positions, key=self.positions.get):
                if self._base_eligible(name, status) and (
                    include_deferred or now >= self.deferred_until.get(name, 0.0)
                ):
                    yield name

    def readiness(self):
        """Decide whether to dispatch, sleep or terminate at one instant."""
        with self.lock:
            now = self.time_fn()
            ready = False
            wake = None
            for name in self.positions:
                if not self._base_eligible(name):
                    continue
                due = self.deferred_until.get(name, 0.0)
                if due <= now:
                    ready = True
                elif wake is None or due < wake:
                    wake = due
            return ready, wake

    def next_deferred_wakeup(self):
        return self.readiness()[1]

    def dispatch(self, worker_id, theory=None):
        with self.lock:
            if worker_id in self.running or len(self.running) >= self.capacity:
                raise RuntimeError('Worker capacity exhausted')
            if theory is None:
                theory = next(self.candidates(), None)
                if theory is None:
                    return None
            elif theory not in self.candidates():
                raise RuntimeError('Theory is not eligible')
            self.deferred_until.pop(theory, None)
            session = self.workspaces[theory].acquire_lease(worker_id)
            self.running[worker_id] = theory
            self.journal.add('dispatch', theory=theory, worker=worker_id, epoch=session.lease_epoch)
            return session

    def release(self, session):
        with self.lock:
            if self.running.get(session.worker_id) == session.workspace.theory_id:
                del self.running[session.worker_id]
                self.enqueue(session.workspace)
