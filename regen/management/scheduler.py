"""Ready-work scheduling with bounded priority for requested providers and consumers."""
from collections import Counter, defaultdict
from contextlib import closing
import sqlite3
from threading import RLock
import time


class Scheduler:
    def __init__(self, journal, workspaces, workers, *, time_fn=time.time, library=None):
        self.lock = RLock()
        self.journal = journal
        self.workspaces = workspaces
        self.capacity = workers
        self.time_fn = time_fn
        self.library = library
        self.planned_demand = Counter(provider for ws in workspaces.values()
                                      for provider in ws.package.get('suggested_imports', ()))
        self.dispatch_count = 0
        self.enqueued_at = {}
        self.positions = {}
        self.seen = set()
        self.blocked = {}
        self.running = {}
        self.deferred_until = {}
        for event in journal.events:
            kind = event['kind']
            if kind == 'enqueue':
                self.positions[event['theory']] = event['seq']
                self.enqueued_at[event['theory']] = self.dispatch_count
                self.seen.add(event['key'])
            elif kind in ('worker_rate_limited', 'worker_stall_deferred'):
                retry_at = event.get('retry_at_unix')
                if isinstance(retry_at, (int, float)):
                    self.deferred_until[event['theory']] = float(retry_at)
            elif kind == 'dispatch':
                self.dispatch_count += 1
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
                event = self.journal.add('enqueue', theory=ws.theory_id, key=key,
                                         waiting=checkpoint.get('waiting'))
                self.positions[ws.theory_id] = event['seq']
                self.enqueued_at[ws.theory_id] = self.dispatch_count
                self.seen.add(key)

    def defer(self, theory, retry_at_unix):
        with self.lock:
            self.deferred_until[theory] = float(retry_at_unix)

    def _base_eligible(self, name):
        ws = self.workspaces[name]
        if ws.meta['schedule_state'] not in ('unattempted', 'suspended'):
            return False
        return (
            name not in self.blocked
            and name not in self.running.values()
            and not ws._migration_draining
            and not ws.pending_native_checks_count()
            and bool(ws.package['contracts'])
        )

    def _artifact_providers(self, ids):
        """Scheduling hints only. The import transaction checks seal identity and closure."""
        if not ids or not self.library:
            return {}
        try:
            uri = self.library.runtime_db_path.as_uri() + '?mode=ro'
            with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
                rows = {}
                keys = sorted(ids)
                for start in range(0, len(keys), 500):
                    batch = keys[start:start + 500]
                    marks = ','.join('?' for _ in batch)
                    for key, theory, seal in db.execute(f'''SELECT a.artifact_id, a.theory_id, e.seal_id
                        FROM live_artifacts a
                        LEFT JOIN certified_exports e ON e.artifact_id=a.artifact_id
                        WHERE a.artifact_id IN ({marks})''', batch):
                        rows[key] = (theory, seal)
                return rows
        except sqlite3.OperationalError:
            # An unavailable derived index cannot hold the ready queue hostage.
            return {}

    def _priorities(self):
        waits = {}
        for name, ws in list(self.workspaces.items()):
            waiting = (ws.meta.get('checkpoint') or {}).get('waiting')
            if waiting and ws.meta['schedule_state'] == 'suspended' and name not in self.blocked:
                waits[name] = waiting
        providers = self._artifact_providers({aid for w in waits.values()
                                              for aid in w.get('waiting_for_artifacts', ())})
        ready, demand = set(), defaultdict(list)
        for name, waiting in waits.items():
            requirements = [(tid, True) for tid in waiting.get('waiting_for_theories', ())]
            requirements.extend(providers.get(aid, (None, None))
                                for aid in waiting.get('waiting_for_artifacts', ()))
            missing = [tid for tid, export in requirements if not export or tid not in self.workspaces
                       or not self.workspaces[tid].meta['sealed']]
            if not missing or (waiting['wait_mode'] == 'any' and len(missing) < len(requirements)):
                ready.add(name)
            else:
                for provider in set(missing) - {None, name}:
                    demand[provider].append(name)
        return ready, demand

    def candidates(self, *, include_deferred=False):
        yield from self._ordered(include_deferred)[0]

    def _ordered(self, include_deferred):
        now = self.time_fn()
        candidates = [name for name in self.positions if self._base_eligible(name)
                      and (include_deferred or now >= self.deferred_until.get(name, 0.0))]
        ready, demand = self._priorities() if self.library and candidates else (set(), {})

        def priority(name):
            ws = self.workspaces[name]
            age = self.dispatch_count - self.enqueued_at[name]
            # After one rotation a repeatedly requested provider must yield to older work.
            if self.library and age >= len(self.workspaces):
                return (0, 0, self.positions[name])
            if name in ready or name in demand:
                return (1, -len(demand.get(name, ())), self.positions[name])
            if ws.meta['schedule_state'] == 'unattempted':
                return (2, -self.planned_demand[name] if self.library else 0, self.positions[name])
            return (3, 0, self.positions[name])

        return sorted(candidates, key=priority), ready, demand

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
            candidates, ready, demand = self._ordered(False)
            if theory is None:
                theory = next(iter(candidates), None)
                if theory is None:
                    return None
            elif theory not in candidates:
                raise RuntimeError('Theory is not eligible')
            self.deferred_until.pop(theory, None)
            session = self.workspaces[theory].acquire_lease(worker_id)
            self.running[worker_id] = theory
            self.dispatch_count += 1
            session.waiting_consumers = sorted(demand.get(theory, ()))
            self.journal.add('dispatch', theory=theory, worker=worker_id, epoch=session.lease_epoch,
                             waiting_consumers=session.waiting_consumers, wait_satisfied=theory in ready)
            return session

    def release(self, session):
        with self.lock:
            if self.running.get(session.worker_id) == session.workspace.theory_id:
                del self.running[session.worker_id]
                self.enqueue(session.workspace)
