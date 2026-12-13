"""FIFO with unattempted priority. Queue order survives coordinator restarts."""
from threading import RLock


class Scheduler:
    def __init__(self, journal, workspaces, workers):
        self.lock = RLock()
        self.journal = journal
        self.workspaces = workspaces
        self.capacity = workers
        self.positions = {}
        self.seen = set()
        self.blocked = {}
        self.running = {}
        for event in journal.events:
            if event['kind'] == 'enqueue':
                self.positions[event['theory']] = event['seq']
                self.seen.add(event['key'])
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

    def candidates(self):
        for status in ('unattempted', 'suspended'):
            for name in sorted(self.positions, key=self.positions.get):
                ws = self.workspaces[name]
                if (ws.meta['schedule_state'] == status and name not in self.blocked
                        and name not in self.running.values() and not ws._migration_draining
                        and not ws.pending_native_checks_count() and ws.package['contracts']):
                    yield name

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
            session = self.workspaces[theory].acquire_lease(worker_id)
            self.running[worker_id] = theory
            self.journal.add('dispatch', theory=theory, worker=worker_id, epoch=session.lease_epoch)
            return session

    def release(self, session):
        with self.lock:
            if self.running.get(session.worker_id) == session.workspace.theory_id:
                del self.running[session.worker_id]
                self.enqueue(session.workspace)
