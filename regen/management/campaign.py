"""Deterministic coordinator. A Campaign owns its run directory until close()."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4
import fcntl
import json
import sqlite3
import threading

from regen.checker._runtime_io import digest, durable
from regen.checker.seal_evidence import validate_seal
from regen.construction.agent_harness import ManagementHooks, TheoryAgentHarness
from regen.construction.workspace import NativeCheckerPool, TheoryWorkspace
from regen.construction.reverification import accepted_receipts
from regen.library.engine import ProofLibrary
from regen.management import integration, publication
from regen.management.budget import Budget
from regen.management.imports import activate, closure, import_provider, rebuild_consumption
from regen.management.lifecycle_tx import migrate, retire, verify_retirement
from regen.management.recovery import read_bundle, code_fingerprint
from regen.management.scheduler import Scheduler
from regen.management.transactions import Journal
from regen.management.workers import ProviderRateLimitError, ProviderRequestError, run_worker


class Campaign(ManagementHooks):
    def __init__(self, root, bundle, checker_factory, *, resume=False, workers=2, slots=1,
                 limits=None, policy='structured_library', environment=None, foundation=None,
                 seal_retries=1, rate_limit_retries=2, memory_mb=8192, worker_close_grace=60):
        if type(worker_close_grace) not in (int, float) or not 0 < worker_close_grace < float('inf'):
            raise ValueError('worker_close_grace must be positive and finite')
        if type(rate_limit_retries) is not int or rate_limit_retries < 0:
            raise ValueError('rate_limit_retries must be a non-negative integer')
        self.worker_close_grace = worker_close_grace
        self.rate_limit_retries = rate_limit_retries
        self._rate_limit_attempts = {}
        if limits is not None and (not isinstance(limits, dict)
                or set(limits) - {'tokens', 'wall_seconds', 'dispatch_tokens', 'theory_tokens',
                                 'dispatch_soft_tokens', 'theory_soft_tokens', 'max_dispatches'}
                or any(type(v) is not int or v <= 0 for v in limits.values())):
            raise ValueError('Budget limits must be named, positive integers')
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.resources = ExitStack()
        self.factory = checker_factory
        self.policy = policy
        self.seal_retries = seal_retries
        self.stopping = threading.Event()
        self.seals = {}
        self.jobs = {}
        self.pending_library = set()
        self._library_lock = threading.Lock()
        self.workspaces = {}
        self.lifecycle_lock = threading.Lock()
        with ExitStack() as startup:
            startup.callback(self.resources.close)
            lock = self.resources.enter_context((self.root / 'campaign.lock').open('a+'))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            plan, packages, self.specs = read_bundle(bundle)
            self.identity = dict(plan=plan, packages=digest(packages), code=code_fingerprint(),
                                 environment=environment, policy=policy, limits=limits or {},
                                 workers=workers, slots=slots, memory_mb=memory_mb, seal_retries=seal_retries,
                                 worker_close_grace=worker_close_grace)
            manifest = self.root / 'campaign.json'
            if resume:
                saved = json.loads(manifest.read_text())
                if saved['identity'] != self.identity:
                    raise ValueError('Campaign identity changed')
                self.id = saved['id']
            else:
                if manifest.exists():
                    raise ValueError('Existing Campaign requires resume')
                self.id = uuid4().hex
                durable(manifest, dict(id=self.id, identity=self.identity), immutable=True)
            self.budget = Budget(self.root, limits or {})
            self.resources.callback(self.budget.close)
            if self.budget.pending():
                raise RuntimeError('Unclosed Worker usage. Verify PID and recover-close-tail first')
            self.journal = Journal(self.root, self.id)
            self.pool = NativeCheckerPool(self.root / 'pool', max_llm_workers=workers,
                                          native_slots=slots, memory_mb=memory_mb)
            self.resources.callback(self.budget.snapshot_native, self.pool.resources.metrics)
            self.resources.callback(self.pool.close)
            self.library = ProofLibrary(self.root / 'library.sqlite', campaign_id=self.id,
                                        foundation_db_path=foundation)
            self.background = self.resources.enter_context(ThreadPoolExecutor(max_workers=slots))
            published = {}
            sealing = {}
            for event in self.journal.events:
                if event['kind'] == 'decision':
                    for image in event['images']:
                        packages[image['package']['theory']] = image['package']
                if event['kind'] == 'library_pending':
                    self.pending_library.add(event['theory'])
                if event['kind'] == 'library_replayed':
                    self.pending_library.difference_update(event['theories'])
                if event['kind'] == 'sealing':
                    sealing[event['theory']] = event
                if event['kind'] == 'published':
                    published[event['theory']] = event['checksum']
            for name, package in packages.items():
                ws = self.open_workspace(name, package)
                if ws.package != package:
                    raise ValueError('Workspace manifest changed: ' + name)
                if name in published:
                    rec = json.loads((ws.root / 'publication.json').read_text())
                    if digest(rec) != published[name] or rec['commit_id'] != ws.journal.replay_snapshot()['commit_id']:
                        raise ValueError('Published seal changed')
                    validate_seal(rec['sealed_state'], rec['seal_evidence'])
                    self.seals[name] = rec
                    if not ws.meta['sealed']:
                        ws.seal_and_archive()
                elif ws.meta['sealed']:
                    raise ValueError('Missing publication')
                elif name in sealing and ws.meta['schedule_state'] != 'blocked':
                    decision = sealing[name]
                    if (decision['head'] != ws.journal.replay_snapshot()['commit_id']
                            or decision['draft'] != ws.current_draft_sha256()):
                        raise ValueError('Sealing snapshot changed')
                    ws.meta.update(schedule_state='sealing', seal_tx=decision['tx_id'], seal_head=decision['head'],
                                   active_worker_id=None)
                    ws._save_meta()
                elif ws.meta['active_worker_id']:
                    ws.force_revoke_lease()
            owned = {}
            for ws in self.workspaces.values():
                state = ws.journal.replay()
                for contract in ws.package['contracts']:
                    key = contract['contract_id']
                    if key in owned:
                        raise ValueError('Conflicting owners')
                    owned[key] = contract
                bindings = state['context_provider_bindings']
                direct = {b['theory']: b['seal_id'] for b in bindings if b['direct']}
                if (closure(self.seals, direct, ws.theory_id) != bindings
                        or ws.checker.imports() != state['context_imports']):
                    raise ValueError('Stale provider context')
                ws._store()[0].read()
            if owned != self.specs:
                raise ValueError('Changed fixed Spec coverage')
            self.reconcile_library()
            self.scheduler = Scheduler(self.journal, self.workspaces, workers)
            for ws in self.workspaces.values():
                self.sync_usage(ws)
                if not ws.package['contracts']:
                    retire(self, ws)
                elif ws.meta['schedule_state'] == 'sealing':
                    self.start_seal(ws)
                elif ws.meta['schedule_state'] == 'blocked':
                    self.scheduler.blocked[ws.theory_id] = ws.meta['reason']
            startup.pop_all()

    def open_workspace(self, name, package):
        ws = TheoryWorkspace(self.root, name, package, checker_factory=self.factory, pool=self.pool, run_id=self.id)
        state = ws.journal.replay()
        if state['context_revision']:
            activate(ws, state)
        receipts = accepted_receipts(ws)
        if receipts.keys() != state['proofs'].keys():
            raise ValueError('Missing accepted receipt')
        if receipts:
            rebuild_consumption(ws.meta, state, receipts)
            for key in state['proofs'].keys() & ws.meta['spec_status'].keys():
                ws.meta['spec_status'][key] = 'green'
            ws._save_meta()
        self.workspaces[name] = self.library.attach_workspace(ws)
        return ws

    def deliver_library(self, ws, deliver):
        """Committed certificates and import journals survive an unavailable SQLite index."""
        try:
            deliver()
        except (sqlite3.OperationalError, OSError) as exc:
            with self._library_lock:
                self.pending_library.add(ws.theory_id)
                self.journal.add('library_pending', theory=ws.theory_id, reason=str(exc))

    def reconcile_library(self):
        # Full replay is idempotent, including a crash before the pending event.
        with self._library_lock:
            self.library.reconcile_from_journals(list(self.workspaces.values()), list(self.seals.values()))
            if self.pending_library:
                self.journal.add('library_replayed', theories=sorted(self.pending_library))
                self.pending_library.clear()

    def sync_usage(self, ws):
        usage = self.budget.usage(ws.theory_id)
        with ws._lock:
            if self.budget.has_operation(ws.theory_id):
                ws.meta['cost_ledger'].update(tokens=usage['input_tokens'] + usage['output_tokens'],
                                              model_input_tokens=usage['input_tokens'],
                                              model_output_tokens=usage['output_tokens'],
                                              model_cached_tokens=usage['cached_input_tokens'])
                ws._save_meta()
        if self.budget.blocked(ws.theory_id):
            self.scheduler.blocked[ws.theory_id] = 'blocked_budget'

    def dispatch(self, theory=None, *, reserve_budget=False):
        with self.scheduler.lock:
            if self.stopping.is_set() or self.budget.exhausted():
                return None
            if self.budget.dispatch_limit_reached():
                for name in list(self.scheduler.candidates()):
                    self.scheduler.blocked[name] = 'max_dispatches'
                return None
            session = self.scheduler.dispatch(uuid4().hex, theory)
            if not session:
                return None
            if reserve_budget:
                try:
                    self.budget.begin(session.worker_id, session.workspace.theory_id)
                except BaseException:
                    session.yield_theory('Dispatch reservation cancelled')
                    self.scheduler.release(session)
                    raise
            return TheoryAgentHarness(session, library=self.library, management=self, policy=self.policy)

    def on_yield(self, *, workspace, checkpoint):
        if workspace.meta['checkpoint'] == checkpoint:
            self.scheduler.enqueue(workspace)
        return super().on_yield(workspace=workspace, checkpoint=checkpoint)

    def request_import(self, *, consumer_workspace, lease_epoch, provider_theory, seal_id,
                       expected_context_revision, reason=''):
        return import_provider(self, consumer_workspace, lease_epoch, provider_theory,
                               seal_id, expected_context_revision, reason)

    def propose_migrate_spec(self, *, source_workspace, lease_epoch, spec_id, target_theory, reason=''):
        with self.lifecycle_lock:
            result = migrate(self, source_workspace, lease_epoch, spec_id, target_theory, reason)
            if not source_workspace.package['contracts']:
                source_workspace.yield_theory(lease_epoch=lease_epoch, summary='Last Spec transferred')
            return result

    def request_seal(self, *, workspace, lease_epoch, source_sha256):
        return publication.submit(self, workspace, lease_epoch, source_sha256)

    def start_seal(self, ws):
        self.jobs[ws.theory_id] = self.background.submit(self._publish, ws)

    def _publish(self, ws):
        try:
            return publication.publish(self, ws)
        except Exception as exc:
            with ws._lock:
                if not ws.meta['sealed']:
                    ws.meta.update(schedule_state='blocked', reason=str(exc))
                    self.scheduler.blocked[ws.theory_id] = str(exc)
                    ws._save_meta()
                    self.journal.add('seal_failed', theory=ws.theory_id, tx_id=ws.meta['seal_tx'], reason=str(exc))
                    return dict(status='blocked', reason=str(exc))
            raise

    def finish(self, harness):
        ws = harness.workspace
        session = harness.session
        try:
            with ws._check_cond:
                ws._check_cond.wait_for(lambda: not ws._migration_draining)
            if ws._recovery_required:
                self.stop()
                return
            if ws.meta['active_worker_id'] == session.worker_id:
                ws.drain(cancel=self.stopping.is_set())
                state = ws.journal.replay()
                if (not self.stopping.is_set() and ws.package['contracts']
                        and all(c['contract_id'] in state['proofs'] for c in ws.package['contracts'])):
                    publication.submit(self, ws, session.lease_epoch, ws.summary_view()['source_sha256'])
                else:
                    session.yield_theory('Worker exited')
            self.sync_usage(ws)
        finally:
            self.scheduler.release(session)
        if not ws.package['contracts'] and not any(r['theory'] == ws.theory_id for r in self.budget.pending()):
            retire(self, ws)

    def _work(self, harness, command, image, timeout):
        tid = harness.workspace.theory_id
        attempts = self._rate_limit_attempts.get(tid, 0)
        try:
            run_worker(harness, self.budget, self.stopping, command, image, timeout,
                       close_grace=self.worker_close_grace,
                       rate_limit_retryable=attempts < self.rate_limit_retries)
            self._rate_limit_attempts.pop(tid, None)
        except ProviderRateLimitError as exc:
            attempts += 1
            self._rate_limit_attempts[tid] = attempts
            if attempts > self.rate_limit_retries:
                self.scheduler.blocked[tid] = f'rate_limited: {exc}'
            else:
                self.journal.add('worker_rate_limited', theory=tid, attempt=attempts, reason=str(exc))
                self.stopping.wait(min(2 ** (attempts - 1), 4))
        except ProviderRequestError as exc:
            self.scheduler.blocked[tid] = str(exc)
        except Exception as exc:
            self.scheduler.blocked[tid] = str(exc)
            if any(row['id'] == harness.session.worker_id for row in self.budget.pending()):
                self.stop()
        finally:
            self.finish(harness)

    def run(self, command, *, image='python:3.11-slim', timeout=1800):
        active = set()
        with ThreadPoolExecutor(max_workers=self.scheduler.capacity) as workers:
            try:
                while True:
                    if self.budget.exhausted():
                        self.stop()
                    # Retry at a quiescent boundary, never scan a journal during a commit.
                    if (not active and self.pending_library and not self.stopping.is_set()
                            and all(job.done() for job in self.jobs.copy().values())):
                        try:
                            self.reconcile_library()
                        except (sqlite3.OperationalError, OSError) as exc:
                            # A stale index must not prevent independent work from running.
                            if next(self.scheduler.candidates(), None) is None:
                                return dict(status='blocked', reasons={'library': str(exc)},
                                            pending_library=sorted(self.pending_library))
                    while len(active) < self.scheduler.capacity and not self.stopping.is_set():
                        harness = self.dispatch(reserve_budget=True)
                        if harness is None:
                            break
                        active.add(workers.submit(self._work, harness, command, image, timeout))
                    gen_active = bool(active) or (not self.stopping.is_set() and next(self.scheduler.candidates(), None) is not None)
                    self.budget.heartbeat(generation_active=gen_active)
                    jobs = set(self.jobs.copy().values())
                    if not active and all(job.done() for job in jobs):
                        for job in jobs:
                            job.result()
                        break
                    done, _ = wait(active | {j for j in jobs if not j.done()},
                                   timeout=1, return_when=FIRST_COMPLETED)
                    for future in done:
                        active.discard(future)
                        future.result()
            finally:
                if active:
                    self.stop()
        self.budget.heartbeat(generation_active=False)
        if self.stopping.is_set():
            return dict(status='partial', reasons=dict(self.scheduler.blocked),
                        pending_usage=self.budget.pending(), metrics=self.report())
        if any(not w.meta['sealed'] and w.meta['schedule_state'] != 'retired' for w in self.workspaces.values()):
            return dict(status='blocked', reasons=dict(self.scheduler.blocked), metrics=self.report())
        try:
            return integration.verify(self)
        except sqlite3.OperationalError as exc:
            return dict(status='blocked', reasons={'library': str(exc)},
                        pending_library=sorted(self.pending_library))

    def stop(self):
        self.stopping.set()

    def verify_retirement(self, ws):
        verify_retirement(self, ws)

    def report(self):
        self.budget.heartbeat(generation_active=False)
        metrics = self.library.campaign_metrics_report(list(self.workspaces.values()), policy=self.policy)
        if isinstance(self.identity['environment'], dict) and self.identity['environment'].get('model') == 'gpt-6.2-sol':
            from regen.management.pricing import sol_estimate
            metrics['model_price_estimate'] = sol_estimate(self.budget.usage())
            metrics['model_price_estimate']['receipts_complete'] = not self.budget.pending()
        metrics['pending_library'] = sorted(self.pending_library)
        metrics['resources'] = self.budget.snapshot_native(
            self.pool.resources.metrics, self.scheduler.capacity, self.pool.native_slots)
        metrics['model_token_attribution'] = self.budget.attribution()
        metrics['per_theory'] = {name: dict(schedule=ws.meta['schedule_state'],
                                            tokens=self.budget.tokens(name),
                                            specs=dict(ws.meta['spec_status']))
                                 for name, ws in self.workspaces.items()}
        return metrics

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.stop()
        self.resources.close()
