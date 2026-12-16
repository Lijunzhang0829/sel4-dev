"""Persistent Theory Workspace, ephemeral Worker lease sessions, migration handshake,
and multi-Theory native Isabelle pool.

Implements all contracts in docs/module-plans/02-theory-construction.md:
- Persistent TheoryWorkspace decoupled from ephemeral TheorySession (lease_epoch fencing)
- Atomic unstarted -> in_progress transition on first proof body / sketch / helper / check
- Mandatory `intended_consumers` (>=1 local Spec) when creating any helper
- C1 per-target oops isolation & same-batch sequential GREEN promotion
- C2 entry-gate protection during in-flight checks + unobstructed open-slot draft edits
- C3 conditional sketch isolation (zero Local GREEN / Library experience / consumption)
- C4 actual helper consumption from BatchWorker v3 Thm_Deps (direct named deps, idempotent)
- C5a voluntary yield (draining/cancelling in-flight checks first) & C5b forced takeover
- M-Race dual-side `pending_native_checks == 0` migration handshake
- P-1Slot / P-2Slots isolated per-Theory native execution with internal resident_limit >= slots
"""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import threading
import time
from uuid import uuid4

from regen.checker._runtime_io import digest, durable, observe_checker_events
from regen.checker.check_executor import CURRENT_RESOURCES, CheckExecutor, NativeResources
from regen.checker.check_tasks import TERMINAL
from regen.construction.async_document import DocumentSnapshot
from regen.construction.consumption import (
    consumption_report,
    empty_ledger,
    mark_helper_accepted,
    record_accepted_dependencies,
    register_helper_intent,
)
from regen.construction.declaration_index import initial_index
from regen.construction.document import (
    DocumentEditError,
    DocumentStore,
    block,
    parse,
    selected_source,
    source_hash,
    validate_document_commit,
)
from regen.construction.independent_checks import run_independent_checks
from regen.construction.sketch import run_conditional_sketch, run_probe
from regen.execution.proof_commits import ProofCommits


class StaleLeaseError(RuntimeError):
    """Raised when an evicted/old Worker attempts an edit or critical-section commit."""


class StaleOwnershipError(RuntimeError):
    """Raised when an edit references a stale ownership_revision or migrated Spec."""


class ReservedByPendingCheckError(RuntimeError):
    """Raised at the edit entry gate when modifying entries/structure reserved by an in-flight check."""


class MigrationRejectedError(RuntimeError):
    """Raised when a Spec cannot be migrated (already in_progress/green, sealed, or inconsistent)."""


class NativeCheckerPool:
    """Shared Native Isabelle Checker pool with optional active-job memory weights.

    Internally guarantees `resident_limit = max(native_slots, 2)` and executor
    thread capacity `>= max(max_llm_workers, native_slots) + 2`, while recording
    slot acquisition and native request intervals for P-1Slot / P-2Slots verification.
    """

    def __init__(self, directory: Path, *, max_llm_workers: int = 2, native_slots: int = 1,
                 threads: int = 2, cpus: float = 2, memory_mb: int = 4096,
                 shared_host_lock_dir: Path | None = None, shared_host_slots: int = 1,
                 native_memory_units: int | None = None):
        if type(max_llm_workers) is not int or max_llm_workers < 1:
            raise ValueError('max_llm_workers must be a positive integer')
        if type(native_slots) is not int or native_slots < 1:
            raise ValueError('native_slots must be a positive integer')
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.max_llm_workers = max_llm_workers
        self.native_slots = native_slots
        internal_resident_limit = max(native_slots, 2)
        self.host_slot_quota = shared_host_slots if shared_host_lock_dir is not None else None
        self.resources = NativeResources(
            slots=native_slots,
            threads=threads,
            resident_limit=internal_resident_limit,
            cpus=cpus,
            memory_mb=memory_mb,
            native_memory_units=native_memory_units,
            shared_host_lock_dir=shared_host_lock_dir,
            shared_host_slots=shared_host_slots,
        )
        executor_workers = max(max_llm_workers, native_slots) + 4
        self.executor = CheckExecutor(self.directory / 'executor', workers=executor_workers)
        self._events_lock = threading.Lock()
        self.events = []
        self._checkers = []

    def register_checker(self, checker):
        with self._events_lock:
            self._checkers.append(checker)

    def discard_checker(self, checker):
        with self.resources.condition:
            self.resources.condition.wait_for(lambda: id(checker) not in self.resources.evicting)
            if id(checker) in self.resources.active:
                raise RuntimeError('cannot dispose active checker')
            self.resources.residents.pop(id(checker), None)
            self.resources.condition.notify_all()
        with self._events_lock:
            if checker in self._checkers:
                self._checkers.remove(checker)
        checker.close_prefix()

    def record_event(self, theory: str, task_id: str, event: str, fields: dict):
        sink = getattr(self, 'telemetry', None)
        if sink:
            sink.emit('native', theory, getattr(self, 'operations', {}).get(theory), task_id,
                      event=event, details={k: fields[k] for k in ('queue_seconds','elapsed_seconds',
                      'host_queue_seconds','outcome','worker','request_id','memory_units') if k in fields})
        with self._events_lock:
            if len(self.events) >= 4096:
                del self.events[:1024]
            self.events.append({
                'monotonic': time.monotonic(),
                'theory': theory,
                'task_id': task_id,
                'event': event,
                **deepcopy(fields),
            })

    def snapshot_events(self):
        with self._events_lock:
            return deepcopy(self.events)

    def close(self):
        with self._events_lock:
            checkers = list(self._checkers)
            self._checkers.clear()
        try:
            self.executor.close()
        finally:
            for ch in checkers:
                close_fn = getattr(ch, 'close', None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
            self.resources.close()


def _validate_journal_transition(package_getter):
    def validate(old, new, event, evidence):
        if event == 'initial':
            if old is not None or new.get('proofs') or new.get('accepted_order'):
                raise ValueError('initial journal state must have empty proofs')
            return
        if event == 'ownership_migration':
            if old is None:
                raise ValueError('ownership migration requires initialized journal')
            if new.get('proofs') != old.get('proofs') or new.get('accepted_order') != old.get('accepted_order'):
                raise ValueError('ownership migration cannot alter accepted proofs')
            return
        if event == 'import_revision':
            if old is None:
                raise ValueError('import revision requires initialized journal')
            if 'rechecks' in evidence:
                from regen.construction.reverification import validate_revision
                validate_revision(old, new, evidence)
            elif old['proofs']:
                raise ValueError('import revision requires revalidation of existing proofs')
            if new.get('proofs') != old.get('proofs') or new.get('accepted_order') != old.get('accepted_order'):
                raise ValueError('import revision cannot alter accepted proofs directly')
            if int(new.get('context_revision', 0)) <= int(old.get('context_revision', 0)):
                raise ValueError('import revision must increment context_revision')
            return
        if event == 'document':
            pkg = evidence.get('package_snapshot') or package_getter()
            validate_document_commit(pkg, old, new, evidence)
            return
        raise ValueError(f'unsupported journal event: {event}')

    return validate


class TheoryWorkspace:
    """Persistent Theory Workspace owning state, journal, draft.thy, and isolated Checker."""

    def __init__(self, run_dir: Path, theory_id: str, package: dict, *,
                 checker_factory, pool: NativeCheckerPool, run_id: str = 'run-v4',
                 experience_publisher=None, commit_notifier=None, adaptation_notifier=None):
        self.run_dir = Path(run_dir).resolve()
        self.theory_id = theory_id
        self.run_id = run_id
        self.pool = pool
        self.experience_publisher = experience_publisher
        self.commit_notifier = commit_notifier
        self.adaptation_notifier = adaptation_notifier
        self.root = self.run_dir / 'theories' / theory_id
        self.root.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._check_cond = threading.Condition(self._lock)
        self._recovery_required = False
        self._closing_epoch = None
        self._active_sync_native_ops = 0
        self._migration_draining = False
        self._in_flight = {}  # task_id -> {'protected': set, 'snapshot': DocumentSnapshot, 'lease_epoch': int, 'unconsumed': bool}

        self.manifest_path = self.root / 'spec_manifest.json'
        self.meta_path = self.root / 'construction_state.json'
        self.doc_dir = self.root / 'document'
        self.work_dir = self.root / 'isabelle'
        self.heaps_dir = self.root / 'heaps'
        self.work_dir.mkdir(parents=True, exist_ok=True)

        if self.manifest_path.is_file():
            import json
            self.package = json.loads(self.manifest_path.read_text(encoding='utf-8'))
        else:
            self.package = deepcopy(package)
            durable(self.manifest_path, self.package)

        self.checker = checker_factory(self.root, self.work_dir, self.heaps_dir, self.package)
        self.heaps_dir.mkdir(parents=True, exist_ok=True)
        self.checker.batch_incremental = True
        self.pool.register_checker(self.checker)

        self.journal = ProofCommits(
            self.root / 'acceptance',
            {'run_id': self.run_id, 'theory': self.theory_id},
            _validate_journal_transition(lambda: self.package),
        )
        state = self.journal.replay()
        if state is None:
            idx = initial_index(self.package, run_id=self.run_id, revision=1)
            init_state = {
                'status': 'generating',
                'reason': '',
                'graph': idx,
                'proofs': {},
                'accepted_order': [],
                'context_revision': 0,
                'context_imports': self.checker.imports(),
                'context_provider_bindings': [],
            }
            state = self.journal.append('initial', init_state, {'origin': 'initial-planning'})
        elif state.get('context_provider_bindings'):
            self.checker.import_all_previous = True
            self.checker.previous_theories = [
                b['checkpoint'] for b in state['context_provider_bindings'] if b.get('checkpoint')
            ]

        if self.meta_path.is_file():
            import json
            self.meta = json.loads(self.meta_path.read_text(encoding='utf-8'))
            self.meta.setdefault('library_cursor', int((self.meta.get('checkpoint') or {}).get('library_cursor', 0)))
            self.meta.setdefault('draft_adaptations', {})
            self.meta.setdefault('attempted_adaptations', [])
            self.meta.setdefault('retrieval_working_sets', {})
            self.meta['cost_ledger'].setdefault('retrieval_chars', 0)
            self.meta['cost_ledger'].setdefault('retrieval_est_tokens', 0)
            self.meta['cost_ledger'].setdefault('model_input_tokens', 0)
            self.meta['cost_ledger'].setdefault('model_output_tokens', 0)
            self.meta['cost_ledger'].setdefault('model_cached_tokens', 0)
        else:
            self.meta = {
                'theory_id': self.theory_id,
                'lease_epoch': 0,
                'active_worker_id': None,
                'schedule_state': 'unattempted',
                'sealed': False,
                'ownership_revision': 1,
                'library_cursor': 0,
                'spec_status': {c['contract_id']: 'unstarted' for c in self.package['contracts']},
                'accepted_revisions': {},  # entry_id -> proof_revision_id
                'committed_receipt_keys': [],
                'draft_adaptations': {},  # entry_id -> {'proof_sha256': str, 'adapted_from': list[str]}
                'attempted_adaptations': [],
                'retrieval_working_sets': {},
                'consumption_ledger': empty_ledger(),
                'cost_ledger': {
                    'tokens': 0,
                    'wall_ms': 0,
                    'native_checks': 0,
                    'retrieval_chars': 0,
                    'retrieval_est_tokens': 0,
                    'model_input_tokens': 0,
                    'model_output_tokens': 0,
                    'model_cached_tokens': 0,
                },
                'checkpoint': None,
            }
            self._save_meta()

        if any('direct' in b for b in state.get('context_provider_bindings', ())):
            self.checker.direct_provider_theories = [
                b['checkpoint'] for b in state['context_provider_bindings'] if b['direct']]
        self._bound_provider_theories = tuple(
            b['theory']
            for b in (state.get('context_provider_bindings') or ())
            if isinstance(b, dict) and b.get('theory') and b.get('direct', True)
        )

        # Ensure draft.thy exists
        DocumentStore(self.doc_dir, self.package, state, self.checker.imports())

    def bound_provider_theories(self) -> tuple[str, ...]:
        """Lock-free O(1) snapshot of bound provider theories for DAG cycle & visibility checks."""
        return self._bound_provider_theories

    def current_draft_sha256(self) -> str:
        """Lightweight SHA-256 of current `draft.thy` without replaying `ProofCommits`."""
        with self._lock:
            draft_path = self.doc_dir / 'draft.thy'
            return source_hash(draft_path.read_text(encoding='utf-8'))

    def library_caller_context(self, *, target_entry_id: str | None = None) -> dict:
        """Return an immutable snapshot of caller visibility & entry metadata for ProofLibrary."""
        from regen.construction.document import parse as parse_doc
        with self._lock:
            _, state = self._store()
            raw_source = (self.doc_dir / 'draft.thy').read_text(encoding='utf-8')
            committed_imports = list(state.get('context_imports', self.checker.imports()))
            entries, _ = parse_doc(raw_source, self.package, committed_imports)
            return {
                'theory_id': self.theory_id,
                'context_revision': int(state.get('context_revision', 0)),
                'committed_imports': committed_imports,
                'provider_bindings': deepcopy(state.get('context_provider_bindings', [])),
                'accepted_revisions': deepcopy(self.meta.get('accepted_revisions', {})),
                'accepted_order': list(state.get('accepted_order', [])),
                'entry_order': [e['id'] for e in entries],
                'entries_by_id': {e['id']: e for e in entries},
                'draft_source_sha256': source_hash(raw_source),
                'target_entry_id': target_entry_id,
            }

    def _save_meta(self):
        durable(self.meta_path, self.meta)

    def _store(self, state=None):
        state = state if state is not None else self.journal.replay()
        return DocumentStore(self.doc_dir, self.package, state, self.checker.imports()), state

    def _assert_lease(self, lease_epoch: int, *, finishing=False):
        if not finishing and (self._closing_epoch == lease_epoch or self._migration_draining):
            raise ReservedByPendingCheckError('Theory is draining for a management operation')
        self._assert_current(lease_epoch)

    def _assert_current(self, lease_epoch):
        if self._recovery_required:
            raise RuntimeError('Incomplete Management transaction requires resume')
        if self.meta.get('sealed'):
            raise StaleLeaseError(f'Theory {self.theory_id} is sealed and read-only')
        if lease_epoch != self.meta['lease_epoch'] or self.meta['active_worker_id'] is None:
            raise StaleLeaseError(
                f'Stale or inactive lease_epoch={lease_epoch} (current={self.meta["lease_epoch"]})'
            )

    def _assert_ownership_revision(self, expected_ownership_revision: int | None):
        if expected_ownership_revision is not None and expected_ownership_revision != self.meta['ownership_revision']:
            raise StaleOwnershipError(
                f'Stale ownership_revision={expected_ownership_revision} '
                f'(current={self.meta["ownership_revision"]})'
            )

    def native_work_active(self):
        """A completed receipt awaiting collection cannot keep a model alive."""
        with self._lock:
            return bool(self._active_sync_native_ops or any(
                row is not None and row['status'] not in TERMINAL
                for row in (self.pool.executor.records.get(k) for k in self._in_flight)))

    def pending_native_checks_count(self) -> int:
        """Count queued, running, and completed-but-unconsumed native checks."""
        with self._lock:
            count = self._active_sync_native_ops
            for tid, info in list(self._in_flight.items()):
                row = self.pool.executor.records.get(tid)
                if info.get('unconsumed', True) or (row is not None and row['status'] not in TERMINAL):
                    count += 1
            return count

    @contextmanager
    def sync_native(self, lease_epoch):
        with self._lock:
            self._assert_lease(lease_epoch)
            self._active_sync_native_ops += 1
        token = CURRENT_RESOURCES.set(self.pool.resources)
        try:
            yield
        finally:
            CURRENT_RESOURCES.reset(token)
            with self._check_cond:
                self._active_sync_native_ops -= 1
                self._check_cond.notify_all()

    def drain(self, *, cancel=False, timeout=180):
        deadline = time.monotonic() + timeout
        while True:
            with self._check_cond:
                if not self.pending_native_checks_count():
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Timed out draining ' + self.theory_id)
                ids = [tid for tid, info in self._in_flight.items()
                       if info['unconsumed'] and tid in self.pool.executor.records]
                if not ids:
                    self._check_cond.wait(min(remaining, 0.1))
                    continue
            for tid in ids:
                if cancel:
                    self.pool.executor.cancel(tid)
                self.wait_check(tid, timeout=remaining)

    @contextmanager
    def exclusive_change(self, lease_epoch):
        with self._lock:
            self._assert_lease(lease_epoch)
            self._closing_epoch = lease_epoch
        try:
            self.drain()
            with self._lock:
                self._assert_current(lease_epoch)
            yield
        finally:
            with self._lock:
                if self._closing_epoch == lease_epoch:
                    self._closing_epoch = None

    def acquire_lease(self, worker_id: str) -> 'TheorySession':
        """Grant exclusive write lease to a Worker, bumping lease_epoch atomically."""
        with self._lock:
            if (self._recovery_required or self.meta.get('active_worker_id') is not None or self._migration_draining
                    or self._closing_epoch is not None or self.meta['schedule_state'] not in ('unattempted', 'suspended')):
                raise StaleLeaseError('Theory is not available for dispatch')
            if self.meta.get('sealed'):
                raise StaleLeaseError(f'Cannot acquire lease on sealed Theory {self.theory_id}')
            self.meta['lease_epoch'] += 1
            self.meta['active_worker_id'] = worker_id
            self.meta['schedule_state'] = 'running'
            self._save_meta()
            return TheorySession(self, worker_id=worker_id, lease_epoch=self.meta['lease_epoch'])

    def force_revoke_lease(self) -> int:
        """Forcibly revoke the active Worker's lease (C5b abnormal takeover)."""
        with self._lock:
            self.meta['lease_epoch'] += 1
            self.meta.pop('drain_request', None)
            self._closing_epoch = None
            self.meta['active_worker_id'] = None
            self.meta['schedule_state'] = 'suspended'
            self._save_meta()
            return self.meta['lease_epoch']

    def seal_and_archive(self):
        """Terminate active runtime and transition workspace to read-only archive."""
        with self._lock:
            if self.pending_native_checks_count() > 0:
                raise RuntimeError('Cannot seal while native checks are pending')
            state = self.journal.replay()
            unproved = [
                c['contract_id'] for c in self.package['contracts']
                if c['contract_id'] not in state['proofs']
            ]
            if unproved:
                raise RuntimeError('Cannot seal Theory with unproved Specs: ' + ', '.join(unproved))
            self.meta['lease_epoch'] += 1
            self.meta['active_worker_id'] = None
            self.meta['sealed'] = True
            self.meta['schedule_state'] = 'sealed'
            self._save_meta()
            worker = getattr(self.checker, '_batch_worker', None)
            if worker is not None:
                worker.close()
                self.checker._batch_worker = None

    # --- Foreground read operations (do NOT freeze unstarted Spec ownership) ---

    def summary_view(self):
        with self._lock:
            store, state = self._store()
            doc = store.read()
            return {
                'theory_id': self.theory_id,
                'lease_epoch': self.meta['lease_epoch'],
                'ownership_revision': self.meta['ownership_revision'],
                'schedule_state': self.meta['schedule_state'],
                'sealed': self.meta['sealed'],
                'source_sha256': doc['source_sha256'],
                'context_revision': state.get('context_revision', 0),
                'committed_imports': list(state.get('context_imports', self.checker.imports())),
                'provider_bindings': deepcopy(state.get('context_provider_bindings', [])),
                'library_cursor': self.meta.get('library_cursor', 0),
                'spec_status': deepcopy(self.meta['spec_status']),
                'accepted_order': list(state['accepted_order']),
                'open_ids': doc['open_ids'],
                'pending_native_checks': self.pending_native_checks_count(),
                'cost_ledger': deepcopy(self.meta['cost_ledger']),
                'checkpoint': deepcopy(self.meta['checkpoint']),
                'last_import': deepcopy(self.meta.get('import_receipts', {}).get(self.meta.get('last_import'))),
                'consumption': consumption_report(self.meta['consumption_ledger']),
            }

    def read_entry(self, entry_id: str):
        with self._lock:
            store, _ = self._store()
            return store.read_entry(entry_id)

    # --- Foreground write operations (lease-fenced & entry-protected) ---

    def _active_protected_entries(self) -> tuple[bool, set[str]]:
        has_pending = False
        protected = set()
        for tid, info in self._in_flight.items():
            row = self.pool.executor.records.get(tid)
            if info.get('unconsumed', True) or (row is not None and row['status'] not in TERMINAL):
                has_pending = True
                protected |= info['protected']
        return has_pending, protected

    def _mark_specs_in_progress(self, spec_ids):
        fixed_ids = {c['contract_id'] for c in self.package['contracts']}
        changed = False
        for sid in spec_ids:
            if sid in fixed_ids and self.meta['spec_status'].get(sid) == 'unstarted':
                self.meta['spec_status'][sid] = 'in_progress'
                changed = True
        if changed:
            self._save_meta()

    def _bind_draft_adaptation(self, entry_id: str, proof_body: str, adapted_from):
        if adapted_from:
            refs = [str(x) for x in adapted_from if str(x).strip()]
            if refs and proof_body.strip() != 'oops':
                self.meta['draft_adaptations'][entry_id] = {
                    'proof_sha256': digest(proof_body.strip()),
                    'adapted_from': list(dict.fromkeys(refs)),
                }
                return
        self.meta['draft_adaptations'].pop(entry_id, None)

    def edit_proofs(self, *, lease_epoch: int, edits: list[dict], base_sha256: str,
                    ownership_revision: int | None = None, cost_tokens: int = 0,
                    adapted_from: list[str] | None = None):
        with self._lock:
            self._assert_lease(lease_epoch)
            self._assert_ownership_revision(ownership_revision)
            has_pending, protected = self._active_protected_entries()
            target_ids = {item.get('entry_id') for item in edits if isinstance(item, dict)}
            if has_pending and (target_ids & protected):
                raise ReservedByPendingCheckError(
                    'Entry is reserved by a pending native check: '
                    + ', '.join(sorted(target_ids & protected))
                )
            clean_edits = [
                {'entry_id': item['entry_id'], 'proof_body': item['proof_body']}
                for item in edits
            ]
            store, _ = self._store()
            res = store.edit_proofs(
                clean_edits,
                base_sha256=base_sha256,
                origin={'lease_epoch': lease_epoch, 'action': 'edit_proofs'},
            )
            for item in edits:
                refs = item.get('adapted_from') if 'adapted_from' in item else adapted_from
                self._bind_draft_adaptation(item['entry_id'], item['proof_body'], refs)
            self.meta['cost_ledger']['tokens'] += int(cost_tokens)
            self._mark_specs_in_progress(res['active_proof_entry_ids'])
            self._save_meta()
            return {
                'source_sha256': res['source_sha256'],
                'edited_entry_ids': res['edited_entry_ids'],
                'spec_status': deepcopy(self.meta['spec_status']),
                'ownership_revision': self.meta['ownership_revision'],
            }

    def add_helper(self, *, lease_epoch: int, helper_id: str, statement: str,
                   intended_consumers: list[str], context: list[str] | None = None,
                   proof_body: str = 'oops', before_entry_id: str | None = None,
                   generalized_from: dict | None = None,
                   adapted_from: list[str] | None = None,
                   base_sha256: str, ownership_revision: int | None = None,
                   cost_tokens: int = 0):
        """Atomically insert/update a local helper, record intent, and mark target Specs in_progress."""
        with self._lock:
            self._assert_lease(lease_epoch)
            self._assert_ownership_revision(ownership_revision)
            has_pending, _ = self._active_protected_entries()
            if has_pending:
                raise ReservedByPendingCheckError(
                    'Structural helper/document edits are blocked while a native check is in flight'
                )
            fixed_ids = {c['contract_id'] for c in self.package['contracts']}
            if (not isinstance(intended_consumers, list) or not intended_consumers
                    or any(not isinstance(x, str) or x not in fixed_ids for x in intended_consumers)):
                raise ValueError(
                    'add_helper requires nonempty intended_consumers referencing local fixed Specs only'
                )
            store, _ = self._store()
            res = store.add_or_update_helper(
                helper_id=helper_id,
                statement=statement,
                context=context,
                proof_body=proof_body,
                before_entry_id=before_entry_id,
                base_sha256=base_sha256,
                origin={'lease_epoch': lease_epoch, 'action': 'add_helper'},
            )
            register_helper_intent(
                self.meta['consumption_ledger'],
                helper_id=helper_id,
                name=res['helper_name'],
                statement=statement,
                intended_consumers=intended_consumers,
                ownership_revision=self.meta['ownership_revision'],
                generalized_from=generalized_from,
            )
            self._bind_draft_adaptation(helper_id, proof_body, adapted_from)
            self.meta['cost_ledger']['tokens'] += int(cost_tokens)
            self._mark_specs_in_progress(intended_consumers)
            self._save_meta()
            return {
                'source_sha256': res['source_sha256'],
                'helper_id': helper_id,
                'helper_name': res['helper_name'],
                'spec_status': deepcopy(self.meta['spec_status']),
                'ownership_revision': self.meta['ownership_revision'],
            }

    def edit_imports_rejected_during_check(self, *, lease_epoch: int, imports: list[str]):
        """Entry-gate check verifying import mutations are rejected during pending checks (C2)."""
        with self._lock:
            self._assert_lease(lease_epoch)
            has_pending, _ = self._active_protected_entries()
            if has_pending:
                raise ReservedByPendingCheckError(
                    'Imports cannot be modified while a native check is in flight'
                )
            raise ValueError('Import revisions must be executed via Generation Management transaction')

    # --- Native check submission & asynchronous consumption ---

    def submit_check(self, *, lease_epoch: int, entry_ids: list[str] | None = None,
                     source_sha256: str | None = None, ownership_revision: int | None = None):
        """Freeze DocumentSnapshot and submit asynchronous per-target check to NativeCheckerPool."""
        with self._lock:
            self._assert_lease(lease_epoch)
            self._assert_ownership_revision(ownership_revision)
            if self._migration_draining:
                raise MigrationRejectedError('Spec migration draining in progress; retry after migration completes')
            has_pending, _ = self._active_protected_entries()
            if has_pending:
                raise ReservedByPendingCheckError(
                    'A native check is already in flight for this Theory; wait_check before submitting another'
                )

            store, snapshot_state = self._store()
            raw_source = store.checked_source(source_sha256)
            entries, bodies = parse(raw_source, self.package, store.imports)
            selected = list(entry_ids) if entry_ids is not None else [
                e['id'] for e in entries if e['id'] in bodies and e['id'] not in snapshot_state['proofs']
            ]
            if not selected:
                raise ValueError('No candidate proof bodies selected for check_theory')
            projected_source = selected_source(
                self.package, snapshot_state, raw_source, store.imports, entry_ids=selected
            )
            # Mark any selected fixed Specs as in_progress atomically at submission!
            self._mark_specs_in_progress(selected)

            task_id = f'{self.theory_id}-chk-{uuid4().hex[:12]}'
            snap_dir = self.pool.executor.root / task_id / 'document-snapshot'
            doc_snapshot = DocumentSnapshot(store.root, snap_dir)
            protected = set(snapshot_state['proofs']) | set(selected)
            bound_ownership_rev = self.meta['ownership_revision']
            bound_package = deepcopy(self.package)
            bound_adaptations = {}
            adaptation_events = []
            for eid in selected:
                info = self.meta['draft_adaptations'].get(eid)
                body_str = (bodies.get(eid) or '').strip()
                if info and body_str and info.get('proof_sha256') == digest(body_str):
                    refs = list(info['adapted_from'])
                    bound_adaptations[eid] = refs
                    attempt_key = digest({
                        'entry_id': eid,
                        'proof_sha256': info['proof_sha256'],
                        'adapted_from': refs,
                    })
                    if attempt_key not in self.meta['attempted_adaptations']:
                        self.meta['attempted_adaptations'].append(attempt_key)
                        adaptation_events.append({
                            'campaign_id': self.run_id,
                            'consumer_theory': self.theory_id,
                            'consumer_entry_id': eid,
                            'proof_sha256': info['proof_sha256'],
                            'source_sha256': source_hash(raw_source),
                            'task_id': task_id,
                            'adapted_from': refs,
                            'attempt_key': attempt_key,
                        })

            self._in_flight[task_id] = {
                'protected': protected,
                'snapshot': doc_snapshot,
                'lease_epoch': lease_epoch,
                'ownership_revision': bound_ownership_rev,
                'unconsumed': True,
                'waiting_check': len(self.pool.resources.active) >= self.pool.native_slots,
            }
            self.meta['cost_ledger']['native_checks'] += 1
            self._save_meta()

        # Notify adaptation attempts outside self._lock!
        if adaptation_events and self.adaptation_notifier is not None:
            for ev in adaptation_events:
                try:
                    self.adaptation_notifier(ev)
                except Exception:
                    pass

        def commit_entry_critical(*, entry_id, entry_node, old_state, new_state, evidence,
                                  segment=1, evidence_path=None):
            """Executed inside background worker thread; MUST re-verify lease & ownership under _lock!"""
            commit_ref = None
            legacy_payload = None
            with self._lock:
                self._assert_current(lease_epoch)
                self._assert_ownership_revision(bound_ownership_rev)
                rev_id = 'proof-rev:' + digest({
                    'theory': self.theory_id,
                    'entry_id': entry_id,
                    'proof_body': new_state['proofs'][entry_id],
                    'context_revision': new_state.get('context_revision', 0),
                    'audit_sha256': evidence['check'].get('audit_sha256'),
                })[:20]
                adapted_refs = list(bound_adaptations.get(entry_id, []))
                helper_meta = deepcopy(
                    (self.meta['consumption_ledger'].get('helpers') or {}).get(entry_id)
                )
                evidence_with_pkg = {
                    **evidence,
                    'package_snapshot': bound_package,
                    'lease_epoch': lease_epoch,
                    'ownership_revision': bound_ownership_rev,
                    'committed_entry_id': entry_id,
                    'proof_revision_id': rev_id,
                    'adapted_from': adapted_refs,
                    'helper_lineage': (helper_meta or {}).get('generalized_from'),
                    'intended_consumers': (helper_meta or {}).get('intended_consumers', []),
                }
                clock = getattr(self, 'experiment_clock', None)
                if clock:
                    evidence_with_pkg['experiment'] = dict(zip(
                        ('segment_id','wall_unix_ms','charged_elapsed_ms'), clock()),
                        task_id=task_id, dispatch_id=self.meta['active_worker_id'])
                committed_state = self.journal.append('document', new_state, evidence_with_pkg)
                head_commit_id = self.journal._verified['commit_id']
                head_sequence = len(self.journal._verified['records'])
                self.meta['accepted_revisions'][entry_id] = rev_id
                if entry_node['role'] == 'contract':
                    self.meta['spec_status'][entry_id] = 'green'
                else:
                    mark_helper_accepted(
                        self.meta['consumption_ledger'],
                        helper_id=entry_id,
                        name=entry_node['name'],
                        statement=entry_node['statement'],
                        proof_revision_id=rev_id,
                    )
                nodes_by_id = {n['id']: n for n in committed_state['graph']['nodes']}
                theory_label = evidence.get('label') or ('Batch_Check_' + digest(self.checker.imports())[:16])
                record_accepted_dependencies(
                    self.meta['consumption_ledger'],
                    theory_label=theory_label,
                    consumer_id=entry_id,
                    consumer_name=entry_node['name'],
                    consumer_revision_id=rev_id,
                    nodes_by_id=nodes_by_id,
                    accepted_revisions=self.meta['accepted_revisions'],
                    check_result=evidence['check'],
                )
                self._save_meta()
                commit_ref = {
                    'campaign_id': self.run_id,
                    'theory_id': self.theory_id,
                    'commit_id': head_commit_id,
                    'sequence': head_sequence,
                    'entry_id': entry_id,
                    'entry_role': entry_node['role'],
                    'name': entry_node['name'],
                    'proof_revision_id': rev_id,
                    'context_revision': committed_state.get('context_revision', 0),
                    'committed_imports': list(committed_state.get('context_imports', self.checker.imports())),
                    'provider_bindings': deepcopy(committed_state.get('context_provider_bindings', [])),
                    'acceptance_dir': str((self.root / 'acceptance').resolve()),
                    'evidence_path': evidence_path,
                    'segment': segment,
                    'adapted_from': adapted_refs,
                }
                legacy_payload = {
                    'theory_id': self.theory_id,
                    'entry_id': entry_id,
                    'entry_role': entry_node['role'],
                    'name': entry_node['name'],
                    'statement': entry_node['statement'],
                    'proof_body': committed_state['proofs'][entry_id],
                    'proof_revision_id': rev_id,
                    'commit_ref': deepcopy(commit_ref),
                }

            # Notify Library / publishers OUTSIDE self._lock so SQLite writes or
            # callback errors never block Theory edits or fail an accepted journal commit!
            if self.commit_notifier is not None and commit_ref is not None:
                try:
                    self.commit_notifier(commit_ref)
                except Exception:
                    pass
            if self.experience_publisher is not None and legacy_payload is not None:
                try:
                    self.experience_publisher(legacy_payload)
                except Exception:
                    pass
            return committed_state, rev_id

        def execute_task(task_dir):
            marker = CURRENT_RESOURCES.set(self.pool.resources)
            observer = lambda ev, fields: self.pool.record_event(self.theory_id, task_id, ev, fields)
            t0 = time.monotonic()
            try:
                with observe_checker_events(observer), doc_snapshot.activate():
                    result = run_independent_checks(
                        bound_package,
                        snapshot_state,
                        projected_source,
                        self.checker,
                        task_dir / 'checks',
                        commit_entry=commit_entry_critical,
                        evidence_origin={'task_id': task_id, 'lease_epoch': lease_epoch},
                    )
                    return result
            finally:
                try:
                    with self._lock:
                        self.meta['cost_ledger']['wall_ms'] += round((time.monotonic() - t0) * 1000)
                        self._save_meta()
                        doc_snapshot.publish_feedback()
                        self._check_cond.notify_all()
                finally:
                    CURRENT_RESOURCES.reset(marker)

        try:
            submitted = self.pool.executor.submit(
                kind='proof_batch',
                theory=self.theory_id,
                binding={
                    'run_id': self.run_id,
                    'lease_epoch': lease_epoch,
                    'ownership_revision': bound_ownership_rev,
                    'source_sha256': source_hash(projected_source),
                },
                request={'selected_ids': selected},
                execute=execute_task,
                owner=self.theory_id,
                task_id=task_id,
            )
        except BaseException:
            with self._check_cond:
                if task_id not in self.pool.executor.records:
                    self._in_flight.pop(task_id, None)
                self._check_cond.notify_all()
            raise
        return {
            'task_id': submitted['task_id'],
            'status': 'waiting_check' if self._in_flight[task_id]['waiting_check'] else submitted['status'],
            'selected_ids': selected,
        }

    def wait_check(self, task_id: str, *, timeout: float = 120.0):
        """Wait for an asynchronous check task to reach terminal state and consume its receipt once."""
        deadline = time.monotonic() + timeout
        while True:
            rem = max(0.05, deadline - time.monotonic())
            row = self.pool.executor.wait([task_id], timeout=min(1.0, rem))[0]
            if row['status'] in TERMINAL:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f'Timed out waiting for check task {task_id}')
        with self._lock:
            info = self._in_flight.get(task_id)
            if info is not None:
                info['unconsumed'] = False
                self._check_cond.notify_all()
        full = self.pool.executor.get(task_id)
        return full

    def redeliver_receipt(self, task_id: str):
        """Idempotent receipt re-read/re-delivery check (C4 & C5b)."""
        full = self.pool.executor.get(task_id)
        with self._lock:
            state = self.journal.replay()
            nodes_by_id = {n['id']: n for n in state['graph']['nodes']}
            theory_label = 'Batch_Check_' + digest(self.checker.imports())[:16]
            for item in (full.get('result') or {}).get('entry_results', ()):
                if item.get('accepted') and item.get('proof_revision_id'):
                    record_accepted_dependencies(
                        self.meta['consumption_ledger'],
                        theory_label=theory_label,
                        consumer_id=item['entry_id'],
                        consumer_name=item['name'],
                        consumer_revision_id=item['proof_revision_id'],
                        nodes_by_id=nodes_by_id,
                        accepted_revisions=self.meta['accepted_revisions'],
                        check_result={
                            'dependency_status': item.get('dependency_status', 'uncollected'),
                            'fact_dependencies': item.get('fact_dependencies'),
                        },
                    )
            self._save_meta()
        return full

    def check_probe(self, *, lease_epoch: int, target_entry_id: str,
                    source_sha256: str | None = None, timeout_seconds: int = 15):
        """Inspect a draft with the same fenced document and native resources as normal checks."""
        with self.sync_native(lease_epoch):
            with self._lock:
                has_pending, _ = self._active_protected_entries()
                if has_pending:
                    raise ReservedByPendingCheckError('Collect the pending check before check_probe')
                store, state = self._store()
                source = store.checked_source(source_sha256)
            return run_probe(
                self.package, state, source, self.checker, target_entry_id=target_entry_id,
                output_dir=self.root / 'probes' / uuid4().hex, timeout_seconds=timeout_seconds,
            )

    def check_sketch(self, *, lease_epoch: int, target_entry_id: str, helper_ids: list[str],
                     source_sha256: str | None = None):
        with self.sync_native(lease_epoch):
            return self._run_sketch(target_entry_id, helper_ids, source_sha256)

    def _run_sketch(self, target_entry_id, helper_ids, source_sha256):
        with self._lock:
            has_pending, _ = self._active_protected_entries()
            if has_pending:
                raise ReservedByPendingCheckError('Wait for in-flight native check before check_sketch')
            store, state = self._store()
            source = store.checked_source(source_sha256)
            self._mark_specs_in_progress([target_entry_id])
            sketch_dir = self.root / 'sketches' / uuid4().hex[:12]

        marker = CURRENT_RESOURCES.set(self.pool.resources)
        try:
            with self.pool.resources.lease(self.checker):
                return run_conditional_sketch(
                    self.package,
                    state,
                    source,
                    self.checker,
                    target_entry_id=target_entry_id,
                    helper_ids=helper_ids,
                    output_dir=sketch_dir,
                )
        finally:
            CURRENT_RESOURCES.reset(marker)

    def advance_library_cursor(self, *, lease_epoch: int, new_cursor: int) -> int:
        """Advance persistent library_cursor monotonically under active lease_epoch (L4)."""
        if type(new_cursor) is not int or new_cursor < 0:
            raise ValueError('new_cursor must be a non-negative integer')
        with self._lock:
            self._assert_lease(lease_epoch)
            current = int(self.meta.get('library_cursor', 0))
            if new_cursor < current:
                raise ValueError(f'library_cursor cannot move backwards ({new_cursor} < {current})')
            if new_cursor > current:
                self.meta['library_cursor'] = new_cursor
                self._save_meta()
            return self.meta['library_cursor']

    def save_retrieval_working_set(self, *, lease_epoch: int, entry_id: str,
                                   draft_source_sha256: str, working_set: dict):
        """Persist retrieval working set bound to (theory, entry_id, draft_source_sha256)."""
        with self._lock:
            self._assert_lease(lease_epoch)
            key = f'{entry_id}:{draft_source_sha256}'
            ws_map = self.meta.setdefault('retrieval_working_sets', {})
            ws_map[key] = deepcopy(working_set)
            # Bound stored working-set snapshots to latest 32 entries to prevent metadata bloat
            while len(ws_map) > 32:
                oldest = next(iter(ws_map))
                ws_map.pop(oldest, None)
            self._save_meta()

    def get_retrieval_working_set(self, *, entry_id: str, draft_source_sha256: str) -> dict:
        with self._lock:
            key = f'{entry_id}:{draft_source_sha256}'
            return deepcopy((self.meta.get('retrieval_working_sets') or {}).get(key, {
                'entry_id': entry_id,
                'draft_source_sha256': draft_source_sha256,
                'recalled_cards': [],
                'expanded_refs': [],
            }))

    def record_retrieval_delivery(self, *, chars: int):
        """Account delivered retrieval/expand payload size without double-counting model API input."""
        if chars <= 0:
            return
        with self._lock:
            self.meta['cost_ledger']['retrieval_chars'] += int(chars)
            self.meta['cost_ledger']['retrieval_est_tokens'] += max(1, (int(chars) + 3) // 4)
            self._save_meta()

    def record_model_usage(self, *, input_tokens: int = 0, output_tokens: int = 0,
                           cached_input_tokens: int = 0):
        with self._lock:
            self.meta['cost_ledger']['model_input_tokens'] += int(input_tokens)
            self.meta['cost_ledger']['model_output_tokens'] += int(output_tokens)
            self.meta['cost_ledger']['model_cached_tokens'] += int(cached_input_tokens)
            self.meta['cost_ledger']['tokens'] += int(input_tokens) + int(output_tokens)
            self._save_meta()

    def apply_certified_import(self, *, provider_theory: str, checkpoint_theory: str,
                               seal_id: str, provider_commit_id: str,
                               expected_context_revision: int,
                               provider_source_files: dict[str, str] | None = None,
                               provider_root_content: str | None = None,
                               provider_heaps_dir: Path | None = None):
        """Management transaction adding a certified provider import and bumping context_revision."""
        import shutil
        from regen.construction.document import block, header, parse as parse_doc

        with self._lock:
            if self.meta.get('sealed'):
                raise RuntimeError(f'Cannot revise imports on sealed Theory {self.theory_id}')
            if self._migration_draining or self.pending_native_checks_count() > 0:
                raise ReservedByPendingCheckError('Drain pending native checks before revising imports')
            store, state = self._store()
            current_ctx_rev = int(state.get('context_revision', 0))
            if current_ctx_rev != int(expected_context_revision):
                raise ValueError(
                    f'context_revision mismatch: expected {expected_context_revision}, current {current_ctx_rev}'
                )
            existing_bindings = list(state.get('context_provider_bindings', []))
            for item in existing_bindings:
                if item.get('theory') == provider_theory:
                    if item.get('seal_id') == seal_id:
                        return {
                            'status': 'already_imported',
                            'context_revision': current_ctx_rev,
                            'committed_imports': list(state.get('context_imports', self.checker.imports())),
                        }
                    raise ValueError(
                        f'Provider {provider_theory} already imported with seal {item.get("seal_id")}'
                    )

            raw_source = store.read()['source']
            old_imports = list(self.checker.imports())
            entries, bodies = parse_doc(raw_source, self.package, old_imports)

            # Stage provider generated theories & Generated_Refine heap if supplied
            if provider_source_files:
                self.checker.generated_dir.mkdir(parents=True, exist_ok=True)
                for stem, text in provider_source_files.items():
                    (self.checker.generated_dir / f'{stem}.thy').write_text(text, encoding='utf-8')
            if provider_root_content is not None:
                self.checker.generated_dir.mkdir(parents=True, exist_ok=True)
                (self.checker.generated_dir / 'ROOT').write_text(provider_root_content, encoding='utf-8')
            if provider_heaps_dir is not None and Path(provider_heaps_dir).is_dir():
                for arch_dir in Path(provider_heaps_dir).iterdir():
                    if not arch_dir.is_dir():
                        continue
                    dst_arch = self.heaps_dir / arch_dir.name
                    (dst_arch / 'log').mkdir(parents=True, exist_ok=True)
                    for item in arch_dir.iterdir():
                        if item.is_file() and item.name == 'Generated_Refine':
                            shutil.copy2(item, dst_arch / item.name)
                    log_dir = arch_dir / 'log'
                    if log_dir.is_dir():
                        for lf in log_dir.iterdir():
                            if lf.is_file() and lf.name.startswith('Generated_Refine'):
                                shutil.copy2(lf, dst_arch / 'log' / lf.name)

            # Close old resident worker before switching session/imports
            worker = getattr(self.checker, '_batch_worker', None)
            if worker is not None:
                worker.close()
                self.checker._batch_worker = None

            self.checker.import_all_previous = True
            if provider_source_files:
                for p_stem in provider_source_files:
                    if p_stem not in self.checker.previous_theories:
                        self.checker.previous_theories = [*self.checker.previous_theories, p_stem]
            if checkpoint_theory not in self.checker.previous_theories:
                self.checker.previous_theories = [*self.checker.previous_theories, checkpoint_theory]
            new_imports = list(self.checker.imports())
            import_name = f'Generated_Refine.{checkpoint_theory}'
            binding_entry = {
                'theory': provider_theory,
                'checkpoint': checkpoint_theory,
                'import_name': import_name,
                'seal_id': seal_id,
                'commit_id': provider_commit_id,
            }
            new_bindings = [*existing_bindings, binding_entry]
            self._bound_provider_theories = tuple(
                b['theory'] for b in new_bindings if isinstance(b, dict) and b.get('theory')
            )
            new_state = deepcopy(state)
            new_state['context_revision'] = current_ctx_rev + 1
            new_state['context_imports'] = new_imports
            new_state['context_provider_bindings'] = new_bindings

            committed = self.journal.append(
                'import_revision',
                new_state,
                {
                    'provider_binding': binding_entry,
                    'previous_context_revision': current_ctx_rev,
                    'new_context_revision': current_ctx_rev + 1,
                },
            )
            rewritten = (
                header(self.package['theory'], new_imports, package=self.package)
                + ''.join(block(e, bodies.get(e['id'])) for e in entries)
                + 'end\n'
            )
            new_store = DocumentStore(self.doc_dir, self.package, committed, new_imports)
            new_sha = new_store._write(
                rewritten,
                {'origin': 'certified-import-revision', 'provider_theory': provider_theory, 'seal_id': seal_id},
            )
            return {
                'status': 'imported',
                'context_revision': committed['context_revision'],
                'committed_imports': new_imports,
                'provider_binding': binding_entry,
                'source_sha256': new_sha,
            }

    def defer_yield(self, epoch, summary, obstacles, *, exiting=False, waiting=None):
        """Fence edits now. Only already submitted work keeps its commit lease."""
        with self._lock:
            self._assert_lease(epoch)
            if not self.pending_native_checks_count():
                return False
            if not exiting and self._active_sync_native_ops:
                return False
            obstacles = list(obstacles or [])
            self._closing_epoch = epoch
            tasks = [tid for tid, info in self._in_flight.items() if info['unconsumed']]
            self.meta.update(schedule_state='draining', drain_request=dict(
                summary=summary, obstacles=obstacles, tasks=tasks, waiting=waiting))
            self._save_meta()
            return True

    def finish_deferred_yield(self, epoch):
        with self._lock:
            self._assert_current(epoch)
            if self._closing_epoch != epoch or self.meta['schedule_state'] != 'draining':
                raise StaleLeaseError('Not the draining lease')
            request = self.meta['drain_request']
            receipts = []
            for tid in request['tasks']:
                row = self.pool.executor.get(tid)
                entries = (row.get('result') or {}).get('entry_results', [])
                receipts.append(dict(task_id=tid, status=row['status'],
                                     unresolved=[(e['entry_id'], e['status']) for e in entries
                                                 if not e['accepted']][:8]))
            return self._complete_yield(epoch, request['summary'], request['obstacles'], receipts,
                                        waiting=request.get('waiting'))

    def yield_theory(self, *, lease_epoch: int, summary: str, library_cursor: int | None = None,
                     obstacles: list[str] | None = None, drain_mode: str = 'wait', waiting=None):
        """Voluntarily suspend this Theory and release the Worker lease & resident worker (C5a)."""
        with self._lock:
            self._assert_lease(lease_epoch)
            if drain_mode not in ('reject', 'wait', 'cancel'):
                raise ValueError('unknown drain mode')
            if drain_mode == 'reject' and self.pending_native_checks_count():
                raise ReservedByPendingCheckError('Drain native checks before yield')
            self._closing_epoch = lease_epoch
        try:
            self.drain(cancel=drain_mode == 'cancel')
            return self._complete_yield(lease_epoch, summary, obstacles, waiting=waiting)
        finally:
            with self._lock:
                if self._closing_epoch == lease_epoch:
                    self._closing_epoch = None

    def _complete_yield(self, lease_epoch, summary, obstacles, receipts=None, *, waiting=None):
        with self._lock:
            self._assert_current(lease_epoch)
            if self.pending_native_checks_count():
                raise ReservedByPendingCheckError('Native operations still active')
            self.meta.pop('drain_request', None)
            final_cursor = int(self.meta.get('library_cursor', 0))
            self._closing_epoch = None
            store, state = self._store()
            doc = store.read()
            unresolved = [
                c['contract_id'] for c in self.package['contracts']
                if c['contract_id'] not in state['proofs']
            ]
            checkpoint = {
                'checkpoint_id': 'ckpt:' + uuid4().hex[:16],
                'lease_epoch': lease_epoch,
                'summary': summary,
                'source_sha256': doc['source_sha256'],
                'accepted_order': list(state['accepted_order']),
                'unresolved_specs': unresolved,
                'obstacles': list(obstacles or []),
                'library_cursor': final_cursor,
                'cost_snapshot': deepcopy(self.meta['cost_ledger']),
            }
            if receipts:
                checkpoint['drained_checks'] = receipts
            if waiting:
                checkpoint['waiting'] = deepcopy(waiting)
            self.meta['checkpoint'] = checkpoint
            self.meta['lease_epoch'] += 1
            self._closing_epoch = None
            self.meta['active_worker_id'] = None
            self.meta['schedule_state'] = 'suspended'
            self._in_flight.clear()
            self._save_meta()
            worker = getattr(self.checker, '_batch_worker', None)
            if worker is not None:
                worker.close()
                self.checker._batch_worker = None
            return deepcopy(checkpoint)


class TheorySession:
    """Ephemeral Worker handle carrying a specific `(worker_id, lease_epoch)` token."""

    def __init__(self, workspace: TheoryWorkspace, *, worker_id: str, lease_epoch: int):
        self.workspace = workspace
        self.worker_id = worker_id
        self.lease_epoch = lease_epoch
        self.waiting_consumers = []

    @property
    def ownership_revision(self) -> int:
        return self.workspace.meta['ownership_revision']

    def read_summary(self):
        return self.workspace.summary_view()

    def read_entry(self, entry_id: str):
        return self.workspace.read_entry(entry_id)

    def edit_proof(self, entry_id: str, proof_body: str, *, base_sha256: str,
                   ownership_revision: int | None = None, cost_tokens: int = 0,
                   adapted_from: list[str] | None = None):
        return self.workspace.edit_proofs(
            lease_epoch=self.lease_epoch,
            edits=[{'entry_id': entry_id, 'proof_body': proof_body}],
            base_sha256=base_sha256,
            ownership_revision=ownership_revision,
            cost_tokens=cost_tokens,
            adapted_from=adapted_from,
        )

    def edit_proofs(self, edits: list[dict], *, base_sha256: str,
                    ownership_revision: int | None = None, cost_tokens: int = 0,
                    adapted_from: list[str] | None = None):
        return self.workspace.edit_proofs(
            lease_epoch=self.lease_epoch,
            edits=edits,
            base_sha256=base_sha256,
            ownership_revision=ownership_revision,
            cost_tokens=cost_tokens,
            adapted_from=adapted_from,
        )

    def add_helper(self, **kwargs):
        return self.workspace.add_helper(lease_epoch=self.lease_epoch, **kwargs)

    def edit_imports(self, imports: list[str]):
        return self.workspace.edit_imports_rejected_during_check(
            lease_epoch=self.lease_epoch, imports=imports
        )

    def submit_check(self, entry_ids: list[str] | None = None, *,
                     source_sha256: str | None = None, ownership_revision: int | None = None):
        return self.workspace.submit_check(
            lease_epoch=self.lease_epoch,
            entry_ids=entry_ids,
            source_sha256=source_sha256,
            ownership_revision=ownership_revision,
        )

    def wait_check(self, task_id: str, *, timeout: float = 120.0):
        with self.workspace._lock:
            self.workspace._assert_current(self.lease_epoch)
            info = self.workspace._in_flight.get(task_id)
            if not info or info['lease_epoch'] != self.lease_epoch:
                raise PermissionError('Check belongs to another Theory or dispatch')
        result = self.workspace.wait_check(task_id, timeout=timeout)
        with self.workspace._lock:
            self.workspace._assert_current(self.lease_epoch)
        return result

    def check_probe(self, *, target_entry_id: str, source_sha256: str | None = None,
                    timeout_seconds: int = 15):
        return self.workspace.check_probe(
            lease_epoch=self.lease_epoch, target_entry_id=target_entry_id,
            source_sha256=source_sha256, timeout_seconds=timeout_seconds,
        )

    def check_sketch(self, *, target_entry_id: str, helper_ids: list[str],
                     source_sha256: str | None = None):
        return self.workspace.check_sketch(
            lease_epoch=self.lease_epoch,
            target_entry_id=target_entry_id,
            helper_ids=helper_ids,
            source_sha256=source_sha256,
        )

    def advance_library_cursor(self, new_cursor: int) -> int:
        return self.workspace.advance_library_cursor(
            lease_epoch=self.lease_epoch, new_cursor=new_cursor
        )

    def save_retrieval_working_set(self, entry_id: str, draft_source_sha256: str, working_set: dict):
        return self.workspace.save_retrieval_working_set(
            lease_epoch=self.lease_epoch,
            entry_id=entry_id,
            draft_source_sha256=draft_source_sha256,
            working_set=working_set,
        )

    def yield_theory(self, summary: str, *, library_cursor: int | None = None,
                     obstacles: list[str] | None = None, drain_mode: str = 'wait', waiting=None):
        return self.workspace.yield_theory(
            lease_epoch=self.lease_epoch,
            summary=summary,
            library_cursor=library_cursor,
            obstacles=obstacles,
            drain_mode=drain_mode,
            waiting=waiting,
        )


def migrate_unstarted_spec(src: TheoryWorkspace, dst: TheoryWorkspace, spec_id: str,
                           *, drain_timeout: float = 120.0, decide=None, lease_epoch=None, preflight=None):
    """Management-facing atomic `Unstarted` Spec migration transaction (M-Race).

    1. Blocks new check submissions on `src` and `dst`, then waits until
       `pending_native_checks == 0` (including queued, running, and completed-but-unconsumed
       tasks) on BOTH sides before acquiring canonical `(min_id, max_id)` locks.
       Thus an in-flight check on `Spec B` in `src` completes and commits cleanly
       against the pre-migration `package` before `Spec A` moves!
    2. Verifies neither side is sealed, `spec_id` is `unstarted` in `src`, and no
       target-specific draft proof body, helper intent, or accepted proof exists
       (raising `MigrationRejectedError` on any violation or inconsistency).
    3. Atomically updates `package['contracts']`, `draft.thy` contract blocks,
       `journal` ownership event, and increments `ownership_revision` on both sides.
    """
    if src.theory_id == dst.theory_id:
        raise MigrationRejectedError('Source and destination Theory must differ')

    first, second = (src, dst) if src.theory_id < dst.theory_id else (dst, src)

    # Phase 1: Set migration draining gate and wait for in-flight checks to finish AND be consumed
    deadline = time.monotonic() + drain_timeout
    with first._lock, second._lock:
        if any(ws._closing_epoch is not None or ws._migration_draining or ws._recovery_required
               or ws.meta['schedule_state'] in {'sealing', 'importing', 'retired', 'blocked'} for ws in (first, second)):
            raise MigrationRejectedError('conflicting management operation')
        first._migration_draining = second._migration_draining = True
    try:
        for ws in (first, second):
            ws.drain(timeout=deadline - time.monotonic())

        # Phase 2: Canonical dual-workspace lock critical section
        with first._lock, second._lock:
            if src.pending_native_checks_count() != 0 or dst.pending_native_checks_count() != 0:
                raise MigrationRejectedError('Concurrent native check detected after drain')
            if src.meta.get('sealed') or dst.meta.get('sealed'):
                raise MigrationRejectedError('Cannot migrate Spec from or into a sealed Theory')

            src_contracts = {c['contract_id']: c for c in src.package['contracts']}
            if spec_id not in src_contracts:
                raise MigrationRejectedError(f'Spec {spec_id} is not owned by {src.theory_id}')
            status = src.meta['spec_status'].get(spec_id)
            if status != 'unstarted':
                raise MigrationRejectedError(
                    f'Spec {spec_id} cannot migrate because its status is {status!r} (frozen once started)'
                )

            # Defensive audit: an `unstarted` Spec must NOT already have any proof body or helper intent!
            src_store, src_state = src._store()
            src_doc = src_store.read()
            if spec_id in src_state['proofs'] or spec_id in src_doc['proofs']:
                raise MigrationRejectedError(
                    f'Audit failure: Spec {spec_id} marked unstarted but has a draft/accepted proof body!'
                )
            for hid, hmeta in src.meta['consumption_ledger']['helpers'].items():
                if spec_id in hmeta.get('intended_consumers', ()):
                    raise MigrationRejectedError(
                        f'Audit failure: Spec {spec_id} marked unstarted but linked by helper {hid}!'
                    )

            dst_store, dst_state = dst._store()
            dst_doc = dst_store.read()
            spec_record = deepcopy(src_contracts[spec_id])
            dst_existing_names = {e['name'] for e in dst_doc['entries']}
            if spec_record['name'] in dst_existing_names:
                raise MigrationRejectedError(
                    f'Destination {dst.theory_id} already contains a declaration named {spec_record["name"]}'
                )

            # Rewrite src draft.thy removing spec_id's oops block while preserving all other drafts/helpers
            src_locations = {}
            parse(src_doc['source'], src.package, src_store.imports, locations=src_locations)
            loc = src_locations[spec_id]
            new_src_source = src_doc['source'][:loc['entry_start']] + src_doc['source'][loc['entry_end']:]

            # Rewrite dst draft.thy appending spec_id's oops block before final `end\n`
            appended_block = block({
                'id': spec_record['contract_id'],
                'role': 'contract',
                'context': list(spec_record.get('contract_owned_context', [])),
                'statement': spec_record['exact_statement'],
            }, None)
            new_dst_source = dst_doc['source'][:-len('end\n')] + appended_block + 'end\n'

            # Update packages
            new_src_pkg = deepcopy(src.package)
            new_src_pkg['contracts'] = [c for c in src.package['contracts'] if c['contract_id'] != spec_id]
            new_dst_pkg = deepcopy(dst.package)
            new_dst_pkg['contracts'] = [*dst.package['contracts'], spec_record]

            # Validate both rewritten documents parse cleanly under updated packages before committing!
            src_entries_after, _ = parse(new_src_source, new_src_pkg, src_store.imports)
            dst_entries_after, _ = parse(new_dst_source, new_dst_pkg, dst_store.imports)

            # Update journal declaration indices (accepted proofs stay 100% untouched)
            from regen.construction.declaration_index import build_index, index_payload_sha256
            new_src_state = deepcopy(src_state)
            new_src_idx = build_index(
                new_src_pkg,
                [n for n in src_state['graph']['nodes'] if n['id'] != spec_id],
                run_id=src.run_id,
                revision=src_state['graph']['revision'] + 1,
            )
            new_src_idx.update(
                context_policy='committed-prefix-v1',
                accepted_order=list(src_state['accepted_order']),
                initial_graph_owner='Theory Agent',
                runtime_graph_owner='Theory Agent',
                execution_mode='file-planner-batch-v1',
            )
            new_src_idx['graph_payload_sha256'] = index_payload_sha256(new_src_idx)
            new_src_state['graph'] = new_src_idx

            new_dst_state = deepcopy(dst_state)
            new_dst_node = {
                'id': spec_record['contract_id'],
                'name': spec_record['name'],
                'role': 'contract',
                'statement': spec_record['exact_statement'],
                'context': list(spec_record.get('contract_owned_context', [])),
            }
            new_dst_idx = build_index(
                new_dst_pkg,
                [*dst_state['graph']['nodes'], new_dst_node],
                run_id=dst.run_id,
                revision=dst_state['graph']['revision'] + 1,
            )
            new_dst_idx.update(
                context_policy='committed-prefix-v1',
                accepted_order=list(dst_state['accepted_order']),
                initial_graph_owner='Theory Agent',
                runtime_graph_owner='Theory Agent',
                execution_mode='file-planner-batch-v1',
            )
            new_dst_idx['graph_payload_sha256'] = index_payload_sha256(new_dst_idx)
            new_dst_state['graph'] = new_dst_idx

            for package in (new_src_pkg, new_dst_pkg):
                package['contract_ids'] = [c['contract_id'] for c in package['contracts']]
            if lease_epoch is not None:
                src._assert_current(lease_epoch)
            def snapshot():
                return [(ws.meta['lease_epoch'], ws.meta['ownership_revision'], ws.meta['schedule_state'],
                         ws.journal.replay_snapshot()['commit_id'], ws.current_draft_sha256(), ws.checker.imports())
                        for ws in (first, second)]

            if preflight:
                captured = snapshot()

        # Both draining gates stay closed. Never wait on the native pool under workspace locks.
        if preflight:
            preflight(new_dst_idx)
        with first._lock, second._lock:
            if preflight and captured != snapshot():
                raise MigrationRejectedError('Migration inputs changed during declaration preflight')
            if lease_epoch is not None:
                src._assert_current(lease_epoch)
            if decide:
                return decide(spec_id, [
                    (src, new_src_pkg, new_src_state, new_src_source),
                    (dst, new_dst_pkg, new_dst_state, new_dst_source),
                ])

            # Legacy in-process transition
            src.package = new_src_pkg
            dst.package = new_dst_pkg
            durable(src.manifest_path, src.package)
            durable(dst.manifest_path, dst.package)

            src.journal.append('ownership_migration', new_src_state, {'migrated_out': spec_id, 'to': dst.theory_id})
            dst.journal.append('ownership_migration', new_dst_state, {'migrated_in': spec_id, 'from': src.theory_id})

            src_store_new = DocumentStore(src.doc_dir, src.package, new_src_state, src.checker.imports())
            dst_store_new = DocumentStore(dst.doc_dir, dst.package, new_dst_state, dst.checker.imports())
            src_sha = src_store_new._write(new_src_source, {'origin': 'spec-migrated-out', 'spec_id': spec_id})
            dst_sha = dst_store_new._write(new_dst_source, {'origin': 'spec-migrated-in', 'spec_id': spec_id})

            src.meta['spec_status'].pop(spec_id, None)
            src.meta['ownership_revision'] += 1
            dst.meta['spec_status'][spec_id] = 'unstarted'
            dst.meta['ownership_revision'] += 1
            src._save_meta()
            dst._save_meta()

            return {
                'migrated_spec_id': spec_id,
                'source_theory': src.theory_id,
                'target_theory': dst.theory_id,
                'source_ownership_revision': src.meta['ownership_revision'],
                'target_ownership_revision': dst.meta['ownership_revision'],
                'source_sha256': src_sha,
                'target_sha256': dst_sha,
                'source_entry_count': len(src_entries_after),
                'target_entry_count': len(dst_entries_after),
            }
    finally:
        for ws in (first, second):
            with ws._lock:
                ws._migration_draining = False
                ws._check_cond.notify_all()
