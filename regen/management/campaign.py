"""Deterministic coordinator. A Campaign owns its run directory until close()."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4
import fcntl
import json
import math
import sqlite3
import threading
import time

from regen.checker._runtime_io import digest, durable
from regen.checker.seal_evidence import validate_seal
from regen.construction.agent_harness import ManagementHooks, TheoryAgentHarness
from regen.construction.workspace import NativeCheckerPool, TheoryWorkspace
from regen.construction.reverification import accepted_receipts
from regen.library.engine import ProofLibrary
from regen.management import import_jobs, integration, publication
from regen.management.budget import Budget
from regen.management.imports import activate, closure, import_provider, rebuild_consumption
from regen.management.lifecycle_tx import migrate, retire, verify_retirement
from regen.management.recovery import read_bundle, code_fingerprint
from regen.management.scheduler import Scheduler
from regen.management.storage import capacity_error, storage_paths, storage_pressure, storage_usage
from regen.management.transactions import Journal
from regen.management.workers import (
    ImportHandoffInterrupted, ProviderRateLimitError, ProviderRequestError, WorkerStalled, run_worker,
)


class Campaign(ManagementHooks):
    def __init__(self, root, bundle, checker_factory, *, resume=False, workers=2, slots=1,
                 limits=None, policy='structured_library', log_mode='research', environment=None, foundation=None,
                 scheduling='demand', seal_retries=1, rate_limit_retries=2, rate_limit_backoff=5.0,
                 rate_limit_max_backoff=60.0, memory_mb=8192, worker_close_grace=60, upgrade=None, until_ms=None):
        if type(worker_close_grace) not in (int, float) or not 0 < worker_close_grace < float('inf'):
            raise ValueError('worker_close_grace must be positive and finite')
        if type(rate_limit_retries) is not int or rate_limit_retries < 0:
            raise ValueError('rate_limit_retries must be a non-negative integer')
        if (type(rate_limit_backoff) not in (int, float) or not math.isfinite(rate_limit_backoff)
                or rate_limit_backoff <= 0
                or type(rate_limit_max_backoff) not in (int, float)
                or not math.isfinite(rate_limit_max_backoff)
                or rate_limit_max_backoff < rate_limit_backoff):
            raise ValueError('rate_limit_backoff and rate_limit_max_backoff must be positive finite numbers')
        if log_mode not in ('research','debug'):
            raise ValueError('Invalid log mode')
        if scheduling not in ('fifo', 'demand'):
            raise ValueError('Invalid scheduling mode')
        self.log_mode = log_mode
        self.worker_close_grace = worker_close_grace
        self.rate_limit_retries = rate_limit_retries
        self.rate_limit_backoff = float(rate_limit_backoff)
        self.rate_limit_max_backoff = float(rate_limit_max_backoff)
        self._rate_limit_attempts = {}
        self._rate_limit_lock = threading.Lock()
        self._stall_attempts = {}
        self._recent_stalls = {}
        self._retry_due = {}
        self._cooldown_until = 0
        if limits is not None and (not isinstance(limits, dict)
                or set(limits) - {'tokens', 'wall_seconds', 'segment_wall_seconds', 'disk_floor_gib', 'dispatch_tokens', 'theory_tokens',
                                 'disk_floor_inodes', 'native_memory_units',
                                 'dispatch_soft_tokens', 'theory_soft_tokens', 'max_dispatches'}
                or any(type(v) is not int or v <= 0 for v in limits.values())):
            raise ValueError('Budget limits must be named, positive integers')
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.storage_paths = storage_paths(self.root, environment)
        self.storage_levels = {}
        self.storage_devices = {}
        self.resources = ExitStack()
        self.factory = checker_factory
        self.policy = policy
        self.seal_retries = seal_retries
        self.stopping = threading.Event()
        self.pausing = False
        self.pause_reason = None
        self.cutoff = None
        self.until_ms = until_ms
        if (upgrade or until_ms is not None) and not resume:
            raise ValueError('Recovery requires resume')
        if until_ms is not None and (type(until_ms) is not int or until_ms <= 0):
            raise ValueError('Invalid cumulative cutoff')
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
            self.identity = dict(
                plan=plan,
                packages=digest(packages),
                code=code_fingerprint(),
                environment=environment,
                policy=policy, log_mode=log_mode, scheduling=scheduling,
                limits=limits or {},
                workers=workers,
                slots=slots,
                memory_mb=memory_mb,
                seal_retries=seal_retries,
                rate_limit_retries=rate_limit_retries,
                rate_limit_backoff=self.rate_limit_backoff,
                rate_limit_max_backoff=self.rate_limit_max_backoff,
                worker_close_grace=worker_close_grace,
            )
            manifest = self.root / 'campaign.json'
            if resume:
                saved = json.loads(manifest.read_text())
                from regen.management.upgrade import verify_resume
                verify_resume(self.root, saved, self.identity, packages, upgrade)
                self.id = saved['id']
            else:
                if manifest.exists():
                    raise ValueError('Existing Campaign requires resume')
                self.id = uuid4().hex
                durable(manifest, dict(id=self.id, identity=self.identity), immutable=True)
            self.budget = Budget(self.root, limits or {})
            self.resources.callback(self.budget.close)
            self.budget.release_reservations()
            if self.budget.pending():
                raise RuntimeError('Unclosed Worker usage. Verify PID and recover-close-tail first')
            from regen.management.telemetry import Telemetry
            self.telemetry = Telemetry(self.root, self.budget)
            self.resources.callback(self.telemetry.close)
            self.journal = Journal(self.root, self.id)
            self.journal.stamp = self.budget.stamp
            self.pool = NativeCheckerPool(self.root / 'pool', max_llm_workers=workers,
                                          native_slots=slots, memory_mb=memory_mb,
                                          native_memory_units=(limits or {}).get('native_memory_units'))
            self.pool.telemetry = self.telemetry
            self.pool.operations = {}
            self.resources.callback(self.budget.snapshot_native, self.pool.resources.metrics)
            self.resources.callback(self.pool.close)
            self.library = ProofLibrary(self.root / 'library.sqlite', campaign_id=self.id,
                                        foundation_db_path=foundation)
            self.background = self.resources.enter_context(ThreadPoolExecutor(max_workers=slots))
            published = {}
            sealing = {}
            # Restore the projection before Scheduler replays cooldowns. The
            # decision and the receipt were committed together in budget.sqlite.
            recorded = {e.get('operation') for e in self.journal.events
                        if e['kind'] in ('worker_rate_limited', 'worker_rate_limit_exhausted')}
            for decision in self.budget.rate_limit_decisions():
                if decision['operation'] not in recorded:
                    self.journal.add(**decision)
            rate_limit_exhausted = {}
            # Older runs have no stall-reset events. A normally settled later
            # dispatch also proves recovery if the process died before logging it.
            completed_workers = {
                row[0] for row in self.budget.db.execute(
                    "SELECT id FROM operations WHERE launch_state='settled' AND usage IS NOT NULL AND note=''")
            }
            for event in self.journal.events:
                if event['kind'] in ('worker_stall_deferred', 'worker_stall_blocked'):
                    tid = event['theory']
                    self._stall_attempts[tid] = event.get('attempt', 4)
                    self._recent_stalls[tid] = event.get('stalled_at_unix', event.get('wall_unix_ms', 0) / 1000)
                    self._cooldown_until = max(self._cooldown_until, event.get('cooldown', 0))
                    if 'retry_at_unix' in event:
                        self._retry_due[tid] = event['retry_at_unix']
                if (event['kind'] == 'worker_stall_reset' or
                        event['kind'] == 'dispatch' and event['worker'] in completed_workers):
                    self._stall_attempts.pop(event['theory'], None)
                    self._recent_stalls.pop(event['theory'], None)
                if event['kind'] == 'dispatch':
                    self._retry_due.pop(event['theory'], None)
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
                if event['kind'] == 'worker_rate_limited':
                    tid = event['theory']
                    self._rate_limit_attempts[tid] = max(
                        self._rate_limit_attempts.get(tid, 0),
                        int(event.get('attempt', 1)),
                    )
                if event['kind'] == 'worker_rate_limit_exhausted':
                    tid = event['theory']
                    self._rate_limit_attempts[tid] = max(
                        self._rate_limit_attempts.get(tid, 0),
                        int(event.get('attempt', self.rate_limit_retries + 1)),
                    )
                    rate_limit_exhausted[tid] = str(event.get('reason') or 'rate_limited')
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
                elif ws.meta['schedule_state'] == 'importing':
                    if not ws.meta.get('pending_import'):
                        raise ValueError('Missing import request')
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
            self.scheduler = Scheduler(self.journal, self.workspaces, workers,
                                       library=self.library if scheduling == 'demand' else None)
            if resume:
                self._check_window()
                if self.budget.exhausted():
                    self.pause('budget_exhausted')
            for ws in self.workspaces.values():
                self.sync_usage(ws)
                if not ws.package['contracts']:
                    retire(self, ws)
                elif ws.meta['schedule_state'] == 'sealing':
                    if not self.pausing:
                        self.start_seal(ws)
                elif ws.meta['schedule_state'] == 'importing':
                    if not self.pausing:
                        import_jobs.start(self, ws)
                elif ws.meta['schedule_state'] == 'blocked':
                    self.scheduler.blocked[ws.theory_id] = ws.meta['reason']
                elif ws.theory_id in rate_limit_exhausted:
                    self.scheduler.blocked[ws.theory_id] = f"rate_limited: {rate_limit_exhausted[ws.theory_id]}"
                elif self._stall_attempts.get(ws.theory_id, 0) > 3:
                    self.scheduler.blocked[ws.theory_id] = 'worker stall retries exhausted'
            startup.pop_all()

    def open_workspace(self, name, package):
        ws = TheoryWorkspace(self.root, name, package, checker_factory=self.factory, pool=self.pool, run_id=self.id)
        ws.experiment_clock = ws.journal.experiment_clock = self.budget.stamp
        ws.journal.published_ms = {}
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
            self.handle_storage_error(exc)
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
            if self.pausing or self.stopping.is_set() or self.budget.exhausted():
                return None
            if self.budget.dispatch_limit_reached():
                for name in list(self.scheduler.candidates(include_deferred=True)):
                    self.scheduler.blocked[name] = 'max_dispatches'
                return None
            for name, reason in list(self.scheduler.blocked.items()):
                if reason == 'max_dispatches':
                    self.scheduler.blocked.pop(name, None)
            session = self.scheduler.dispatch(uuid4().hex, theory)
            if not session:
                return None
            reserved = False
            try:
                from regen.management.storage import restore_context
                restore_context(self, session.workspace)
                if reserve_budget:
                    self.budget.begin(session.worker_id, session.workspace.theory_id, reservation=True)
                    reserved = True
                self.pool.operations[session.workspace.theory_id] = session.worker_id
                self.telemetry.emit('dispatch', session.workspace.theory_id, session.worker_id, epoch=session.lease_epoch)
                return TheoryAgentHarness(session, library=self.library, management=self, policy=self.policy)
            except BaseException:
                if reserved:
                    self.budget.abort_unstarted(session.worker_id, 'Worker did not start')
                session.yield_theory('Dispatch reservation cancelled')
                self.scheduler.release(session)
                raise

    def on_yield(self, *, workspace, checkpoint):
        if workspace.meta['checkpoint'] == checkpoint:
            self.scheduler.enqueue(workspace)
        return super().on_yield(workspace=workspace, checkpoint=checkpoint)

    def request_import(self, *, consumer_workspace, lease_epoch, provider_theory, seal_id,
                       expected_context_revision, reason='', background=False, request_id=None):
        if background:
            return import_jobs.submit(self, consumer_workspace, lease_epoch, request_id, provider_theory,
                                      seal_id, expected_context_revision, reason)
        return import_provider(self, consumer_workspace, lease_epoch, provider_theory,
                               seal_id, expected_context_revision, reason)

    def import_status(self, workspace, request_id):
        return import_jobs.status(workspace, request_id)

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
        t0 = self.budget.clock()
        try:
            with self.telemetry.observe('seal', ws.theory_id):
                return publication.publish(self, ws)
        except Exception as exc:
            if self.handle_storage_error(exc):
                # Keep the original sealing decision replayable after space is restored.
                return dict(status='partial', reason='storage_full')
            with ws._lock:
                if not ws.meta['sealed']:
                    ws.meta.update(schedule_state='blocked', reason=str(exc))
                    self.scheduler.blocked[ws.theory_id] = str(exc)
                    ws._save_meta()
                    self.journal.add('seal_failed', theory=ws.theory_id, tx_id=ws.meta['seal_tx'], reason=str(exc))
                    return dict(status='blocked', reason=str(exc))
            raise
        finally:
            self.budget.record_phase_duration('background_seal', self.budget.clock() - t0)

    background_drains = True
    cancel_grace_seconds = 30

    def _finish_drain(self, session):
        ws = session.workspace
        epoch = session.lease_epoch
        cancel_at = None
        try:
            while ws.pending_native_checks_count():
                cancel = self.pausing or self.stopping.is_set()
                if cancel and cancel_at is None:
                    cancel_at = time.monotonic()
                try:
                    # A polling deadline is not a deadline for a native proof.
                    ws.drain(cancel=cancel, timeout=1)
                except TimeoutError:
                    if cancel_at is not None and time.monotonic() - cancel_at >= self.cancel_grace_seconds:
                        raise
            checkpoint = ws.finish_deferred_yield(epoch)
        except (TimeoutError, RuntimeError, OSError, sqlite3.Error) as exc:
            if self.handle_storage_error(exc):
                return
            if isinstance(exc, sqlite3.Error):
                raise
            with ws._lock:
                if ws.meta['lease_epoch'] != epoch:
                    return
                reason = 'Native drain failed: ' + str(exc)
                ws.meta.update(schedule_state='blocked', reason=reason,
                               lease_epoch=epoch + 1, active_worker_id=None)
                ws._closing_epoch = None
                ws._save_meta()
                self.scheduler.blocked[ws.theory_id] = reason
            self.journal.add('drain_failed', theory=ws.theory_id, reason=reason)
            return
        self.on_yield(workspace=ws, checkpoint=checkpoint)
        self.telemetry.emit('drained', ws.theory_id, session.worker_id,
                            checkpoint_id=checkpoint['checkpoint_id'])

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
                if (ws.meta['schedule_state'] == 'draining' or
                        ws.defer_yield(session.lease_epoch, 'Worker exited', [], exiting=True)):
                    self.sync_usage(ws)
                    self.telemetry.emit('draining', ws.theory_id, session.worker_id,
                                        pending=ws.pending_native_checks_count())
                    if self.stopping.is_set():
                        self._finish_drain(session)
                    else:
                        self.jobs[('drain', ws.theory_id)] = self.background.submit(
                            self._finish_drain, session)
                    return
                state = ws.journal.replay()
                if (not self.pausing and not self.stopping.is_set() and ws.package['contracts']
                        and all(c['contract_id'] in state['proofs'] for c in ws.package['contracts'])):
                    publication.submit(self, ws, session.lease_epoch, ws.summary_view()['source_sha256'])
                else:
                    session.yield_theory('Worker exited')
            self.sync_usage(ws)
        finally:
            self.scheduler.release(session)
        if not ws.package['contracts'] and not any(r['theory'] == ws.theory_id for r in self.budget.pending()):
            retire(self, ws)

    def _defer_stall(self, tid, op):
        with self._rate_limit_lock:
            now = self.scheduler.time_fn()
            attempt = self._stall_attempts.get(tid, 0) + 1
            self._stall_attempts[tid] = attempt
            self._recent_stalls[tid] = now
            if sum(now - t <= 300 for t in self._recent_stalls.values()) >= 2:
                self._cooldown_until = max(self._cooldown_until, now + min(300, 60 * attempt))
            fields = dict(theory=tid, operation=op, attempt=attempt,
                          stalled_at_unix=now, cooldown=self._cooldown_until)
            if attempt > 3:
                self.journal.add('worker_stall_blocked', **fields)
                self.scheduler.blocked[tid] = 'worker stall retries exhausted'
                return
            due = now + (30, 120, 300)[attempt - 1]
            self.journal.add('worker_stall_deferred', retry_at_unix=due, **fields)
            self._retry_due[tid] = due
            self.scheduler.defer(tid, due)

    def _work(self, harness, command, image, timeout):
        tid = harness.workspace.theory_id

        def rate_limit_decision(reason):
            with self._rate_limit_lock:
                attempt = self._rate_limit_attempts.get(tid, 0) + 1
            fields = dict(theory=tid, operation=harness.session.worker_id, attempt=attempt, reason=reason)
            if attempt > self.rate_limit_retries:
                return dict(kind='worker_rate_limit_exhausted', **fields)
            delay = min(self.rate_limit_backoff * (2 ** (attempt - 1)), self.rate_limit_max_backoff)
            return dict(kind='worker_rate_limited', backoff_seconds=delay,
                        retry_at_unix=self.scheduler.time_fn() + delay, **fields)

        try:
            with self._rate_limit_lock:
                due = self._retry_due.pop(tid, None)
            if due is not None:
                self.telemetry.emit('worker_retry_started', tid, harness.session.worker_id,
                                    retry_at_unix=due, ready_wait_seconds=max(0, self.scheduler.time_fn() - due))
            run_worker(harness, self.budget, self.stopping, command, image, timeout,
                       close_grace=self.worker_close_grace, rate_limit_decision=rate_limit_decision)
            with self._rate_limit_lock:
                if tid in self._stall_attempts:
                    self.journal.add('worker_stall_reset', theory=tid, operation=harness.session.worker_id)
                self._stall_attempts.pop(tid, None)
                self._recent_stalls.pop(tid, None)
        except ImportHandoffInterrupted:
            op = harness.session.worker_id
            if not self.budget.interrupt_stalled(op, reason='interrupted after import handoff'):
                self.stop()
            self.journal.add('import_handoff_interrupted', theory=tid, operation=op)
        except WorkerStalled:
            op = harness.session.worker_id
            # run_worker has closed the model container and RPC server by this point.
            if (any(row['id'] == op for row in self.budget.pending())
                    and not self.budget.interrupt_stalled(op)):
                self.stop()
            else:
                self._defer_stall(tid, op)
        except ProviderRateLimitError as exc:
            event = exc.decision
            with self._rate_limit_lock:
                self._rate_limit_attempts[tid] = event['attempt']
            if event['kind'] == 'worker_rate_limit_exhausted':
                self.scheduler.blocked[tid] = f'rate_limited: {exc}'
            else:
                self.scheduler.defer(tid, event['retry_at_unix'])
            self.journal.add(**event)
        except ProviderRequestError as exc:
            self.scheduler.blocked[tid] = str(exc)
        except Exception as exc:
            if self.handle_storage_error(exc):
                return
            self.budget.abort_unstarted(harness.session.worker_id, 'Worker did not start')
            self.scheduler.blocked[tid] = str(exc)
            if any(row['id'] == harness.session.worker_id for row in self.budget.pending()):
                self.stop()
        finally:
            self.budget.abort_unstarted(harness.session.worker_id, 'Worker did not start')
            self.finish(harness)
            self.telemetry.emit('finish', tid, harness.session.worker_id, reason=self.scheduler.blocked.get(tid),
                                state=harness.workspace.meta['schedule_state'])
            if (self.log_mode == 'research' and not self.stopping.is_set()
                    and self.pause_reason not in ('disk_floor', 'storage_unavailable')
                    and getattr(harness.workspace.checker, 'shared_heaps', None)
                    and not any(r['id'] == harness.session.worker_id for r in self.budget.pending())):
                from regen.management.storage import archive_dispatch
                archive_dispatch(self, harness)

    def pause(self, reason='requested', cutoff=None):
        if not self.pausing:
            self.cutoff = self.budget.stamp()[2] if cutoff is None else cutoff
            self.pause_reason = reason
            self.pausing = True

    def handle_storage_error(self, exc):
        code = capacity_error(exc)
        if not code:
            return False
        self.pause('storage_full')
        self.stop()
        self.telemetry.emit('storage_error', code=code)
        return True

    def _check_window(self):
        limits = self.budget.limits
        if self.telemetry.storage_full:
            self.pause('storage_full')
            self.stop()
        if self.until_ms is not None and self.budget.stamp()[2] >= self.until_ms:
            self.pause('cumulative_cutoff', self.until_ms)
        if 'segment_wall_seconds' in limits:
            deadline = int((self.budget.offset + limits['segment_wall_seconds']) * 1000)
            if self.budget.stamp()[2] >= deadline:
                self.pause('segment_elapsed', deadline)
        try:
            self.storage_devices = storage_usage(self.storage_paths)
        except OSError as exc:
            self.telemetry.emit('storage_unavailable', errno=exc.errno)
            self.pause('storage_unavailable')
            return
        evict = False
        for device, usage in self.storage_devices.items():
            level = storage_pressure(usage, limits)
            if self.storage_levels.get(device, 'ok') != level:
                self.telemetry.emit('disk_level', device=device, level=level, **usage)
                self.storage_levels[device] = level
                evict |= level == 'evict'
            if level in ('pause', 'stop'):
                self.pause('disk_floor')
            if level == 'stop':
                self.stop()
        if evict and not self.pausing:
            from regen.management.storage import evict_cold
            try:
                evict_cold(self)
            except OSError as exc:
                self.telemetry.emit('heap_warning', error=str(exc))
                if not self.handle_storage_error(exc):
                    self.pause('disk_floor')

    def run(self, command, *, image='python:3.11-slim', timeout=1800):
        try:
            return self._run_segment(command, image=image, timeout=timeout)
        except (OSError, sqlite3.Error) as exc:
            # If durable writes fail, leave the segment interrupted for review.
            # Never report a snapshot that failed to freeze.
            self.handle_storage_error(exc)
            raise

    def _run_segment(self, command, *, image, timeout):
        from regen.management.snapshots import freeze
        self.budget.open_segment()
        result = self._run(command, image=image, timeout=timeout)
        if self.journal.pending:
            raise RuntimeError('Recover incomplete transaction before snapshot')
        reason = self.pause_reason or result.get('status', 'verified')
        cutoff = self.cutoff if self.cutoff is not None else self.budget.stamp()[2] + 1
        folder = freeze(self, cutoff, reason)
        self.journal.add('cutoff', snapshot=json.loads((folder / 'manifest.json').read_text())['snapshot_id'])
        self.budget.close_segment(cutoff, reason)
        if self.log_mode == 'research' and reason not in ('disk_floor', 'storage_unavailable'):
            from regen.management.storage import compact_completed
            compact_completed(self)
        if self.pausing:
            result.update(pause_reason=reason, snapshot=str(folder))
        return result

    def _run(self, command, *, image='python:3.11-slim', timeout=1800):
        active = set()
        with ThreadPoolExecutor(max_workers=self.scheduler.capacity) as workers:
            try:
                while True:
                    self._check_window()
                    self.telemetry.sample(self)
                    if self.budget.exhausted():
                        self.stop()
                    # Retry at a quiescent boundary, never scan a journal during a commit.
                    if (not self.pausing and not active and self.pending_library and not self.stopping.is_set()
                            and all(job.done() for job in self.jobs.copy().values())):
                        try:
                            self.reconcile_library()
                        except (sqlite3.OperationalError, OSError) as exc:
                            if self.handle_storage_error(exc):
                                continue
                            # A stale index must not prevent independent work from running.
                            ready, next_wake = self.scheduler.readiness()
                            if not ready and next_wake is None:
                                return dict(status='blocked', reasons={'library': str(exc)},
                                            pending_library=sorted(self.pending_library))
                    while len(active) < self.scheduler.capacity and not self.pausing and not self.stopping.is_set():
                        if self.scheduler.time_fn() < self._cooldown_until:
                            break
                        harness = self.dispatch(reserve_budget=True)
                        if harness is None:
                            break
                        try:
                            fut = workers.submit(self._work, harness, command, image, timeout)
                        except BaseException:
                            self.budget.abort_unstarted(harness.session.worker_id, 'Worker did not start')
                            self.finish(harness)
                            raise
                        active.add(fut)
                    ready, next_wake = self.scheduler.readiness() if not self.pausing and not self.stopping.is_set() else (False, None)
                    jobs_by_key = self.jobs.copy()
                    jobs = set(jobs_by_key.values())
                    pending_jobs = {j for j in jobs if not j.done()}
                    background_generation = any(
                        isinstance(k, tuple) and k[0] in ('drain', 'import') and j in pending_jobs
                        for k, j in jobs_by_key.items())
                    gen_active = bool(active) or ready or background_generation
                    self.budget.heartbeat(
                        generation_active=gen_active,
                        seal_verify_active=(not gen_active and bool(pending_jobs)),
                    )
                    if not active and not pending_jobs:
                        for job in jobs:
                            job.result()
                        # A drain may have re-enqueued a Theory since the readiness sample.
                        if not self.pausing and not self.stopping.is_set():
                            ready, next_wake = self.scheduler.readiness()
                        if ready and not self.stopping.is_set():
                            if self.scheduler.time_fn() < self._cooldown_until:
                                self.stopping.wait(0.5)
                            continue
                        if next_wake is None or self.stopping.is_set() or self.budget.exhausted():
                            break
                        wait_s = min(0.5, max(0.02, next_wake - self.scheduler.time_fn()))
                        self.stopping.wait(wait_s)
                        continue
                    wait_timeout = 1.0
                    if next_wake is not None:
                        wait_timeout = min(1.0, max(0.02, next_wake - self.scheduler.time_fn()))
                    done, _ = wait(active | pending_jobs, timeout=wait_timeout, return_when=FIRST_COMPLETED)
                    for future in done:
                        active.discard(future)
                        future.result()
            finally:
                if active:
                    self.stop()
        self.budget.heartbeat(generation_active=False, seal_verify_active=False)
        self._check_window()
        if self.pausing or self.stopping.is_set():
            return dict(status='partial', reasons=dict(self.scheduler.blocked),
                        pending_usage=self.budget.pending(), metrics=self.report())
        if any(not w.meta['sealed'] and w.meta['schedule_state'] != 'retired' for w in self.workspaces.values()):
            return dict(status='blocked', reasons=dict(self.scheduler.blocked), metrics=self.report())
        try:
            self.budget.heartbeat(generation_active=False, seal_verify_active=True)
            with self.telemetry.observe('verification'):
                return integration.verify(self)
        except sqlite3.OperationalError as exc:
            if self.handle_storage_error(exc):
                return dict(status='partial', pending_usage=self.budget.pending(),
                            pending_library=sorted(self.pending_library))
            return dict(status='blocked', reasons={'library': str(exc)},
                        pending_library=sorted(self.pending_library))
        finally:
            self.budget.heartbeat(generation_active=False, seal_verify_active=False)

    def stop(self):
        self.stopping.set()

    def verify_retirement(self, ws):
        verify_retirement(self, ws)

    def report(self):
        self.budget.heartbeat(generation_active=False)
        metrics = self.library.campaign_metrics_report(list(self.workspaces.values()), policy=self.policy)
        metrics['unknown_usage'] = self.budget.unknown_usage()
        metrics['receipts_complete'] = not (metrics['unknown_usage'] or self.budget.pending())
        if isinstance(self.identity['environment'], dict) and self.identity['environment'].get('model') == 'gpt-6.2-sol':
            from regen.management.pricing import sol_estimate
            metrics['model_price_estimate'] = sol_estimate(self.budget.usage())
            metrics['model_price_estimate']['receipts_complete'] = metrics['receipts_complete']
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
