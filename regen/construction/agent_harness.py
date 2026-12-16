"""Theory Subagent Harness bridging Construction, Proof Library, and Management.

Implements the three-port contract in docs/module-plans/03-proof-library-and-agent-harness.md:
1. Construction Port: bound server-side to one `(TheoryWorkspace, TheorySession, lease_epoch)`.
2. Library Port: policy-gated compact retrieval, on-demand expansion, persistent working-set
   tracking across Worker handoffs, and exact retrieval character/token accounting.
3. Management Port: narrow `ManagementHooks` interface (`request_import`, `propose_migrate_spec`,
   `on_yield`, `request_seal`) plus `StubManagementHooks` capable of real Isabelle sealing and
   certified import revision for standalone/integration testing.
"""
from collections import Counter, OrderedDict, deque
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import socketserver
import sqlite3
import threading
import time

from regen import removesuffix
from regen.checker._runtime_io import digest, durable, freeze_evidence
from regen.checker.check_executor import CURRENT_RESOURCES, observe_native_wait
from regen.checker.seal_evidence import _checkpoint_theory_name, bind_seal, validate_seal
from regen.construction.workspace import (
    MigrationRejectedError,
    ReservedByPendingCheckError,
    StaleLeaseError,
    StaleOwnershipError,
    TheorySession,
    TheoryWorkspace,
    migrate_unstarted_spec,
)
from regen.library.engine import ProofLibrary
from regen.library.schema import POLICIES
from regen.library.visibility import would_introduce_import_cycle

MAX_DIAGNOSTIC_PREVIEW_CHARS = 900


def _compact_diagnostic(text: str) -> str:
    if not isinstance(text, str) or len(text) <= MAX_DIAGNOSTIC_PREVIEW_CHARS:
        return text or ''
    return text[:MAX_DIAGNOSTIC_PREVIEW_CHARS] + f'\n... [truncated {len(text) - MAX_DIAGNOSTIC_PREVIEW_CHARS} chars]'


def build_resume_brief(workspace: TheoryWorkspace, library: ProofLibrary | None = None) -> dict:
    """Build a compact, fixed-budget Resume Brief (<700 tokens even on 300-Spec single_theory)."""
    summary = workspace.summary_view()
    new_lib = library.count_new_relevant(workspace) if library is not None else None
    ckpt = summary.get('checkpoint')
    spec_status = summary['spec_status']
    accepted_order = summary['accepted_order']
    open_ids = summary['open_ids']
    status_counts = dict(Counter(spec_status.values()))
    if len(spec_status) <= 40:
        bounded_spec_status = spec_status
        spec_status_truncated = False
    else:
        # Prioritize non-green specs so Agent immediately sees actionable targets
        non_green = [(k, v) for k, v in spec_status.items() if v != 'green']
        green = [(k, v) for k, v in spec_status.items() if v == 'green']
        bounded_spec_status = dict((non_green + green)[:40])
        spec_status_truncated = True
    return {
        'theory_id': summary['theory_id'],
        'lease_epoch': summary['lease_epoch'],
        'ownership_revision': summary['ownership_revision'],
        'context_revision': summary['context_revision'],
        'committed_imports': summary['committed_imports'],
        'source_sha256': summary['source_sha256'],
        'spec_status_counts': status_counts,
        'spec_status': bounded_spec_status,
        'spec_status_truncated': spec_status_truncated,
        'accepted_count': len(accepted_order),
        'accepted_order': accepted_order[-24:],
        'accepted_order_truncated': len(accepted_order) > 24,
        'open_count': len(open_ids),
        'open_ids': open_ids[:32],
        'open_ids_truncated': len(open_ids) > 32,
        'library_cursor': summary['library_cursor'],
        'new_library_items': new_lib['new_relevant_count'] if new_lib else 0,
        'prior_yield_summary': ((ckpt or {}).get('summary') or '')[:400] or None,
        'last_import': (dict(request_id=summary['last_import']['request_id'], **summary['last_import']['result'])
                        if summary.get('last_import') else None),
        'prior_waiting': {k: v[:8] if isinstance(v, list) else v
                          for k, v in (ckpt or {}).get('waiting', {}).items()},
        'drained_checks': (ckpt or {}).get('drained_checks', [])[:4],
        'prior_obstacles': list((ckpt or {}).get('obstacles') or ())[:8],
    }


def seal_theory_with_isabelle(workspace: TheoryWorkspace, *,
                              provider_records: list[dict] = (), archive=True, stages=None) -> dict:
    """Run real Isabelle complete-theory check, dependency/EXPORTED_THM audit, and Sealed_Refine build.

    Used by Management (and StubManagementHooks in L2) to produce a genuine,
    cryptographically validated seal certificate and provider heap image.
    """
    with workspace._lock:
        if workspace.pending_native_checks_count() > 0:
            raise ReservedByPendingCheckError('Drain pending native checks before sealing')
        state = workspace.journal.replay()
        head_commit_id = workspace.journal._verified['commit_id']
        unproved = [
            c['contract_id'] for c in workspace.package['contracts']
            if c['contract_id'] not in state['proofs']
        ]
        if unproved:
            raise ValueError('Cannot seal Theory with unproved fixed Specs: ' + ', '.join(unproved))

    checker = workspace.checker
    marker = CURRENT_RESOURCES.set(workspace.pool.resources)
    try:
        graph = deepcopy(state['graph'])
        proofs = deepcopy(state['proofs'])
        stem = _checkpoint_theory_name(graph['file_slot'])

        # Stage any bound provider `.thy` files (including transitive closure) plus this theory's published source
        checker.generated_dir.mkdir(parents=True, exist_ok=True)
        for prec in provider_records:
            src_map = prec.get('source_files') or {prec['checkpoint_theory']: prec['published_source']}
            for tname, tsrc in src_map.items():
                (checker.generated_dir / f'{tname}.thy').write_text(tsrc, encoding='utf-8')
        provider_theories = list(checker.previous_theories)

        published_src = checker.complete_source(graph, proofs, theory_name=stem)
        (checker.generated_dir / f'{stem}.thy').write_text(published_src, encoding='utf-8')

        complete_src = checker._complete_theory_source(
            graph, proofs, theory_name='Complete_' + stem, diagnostic_markers=True
        )
        def run_stage(name, operation, *args):
            if stages is None:
                result = freeze_evidence(operation(*args))
            else:
                result = stages.run(name, operation, *args)
            if result.get('verdict') != 'green':
                failure = TimeoutError if result.get('returncode') == 124 else RuntimeError
                raise failure(f'Seal {name} failed for {workspace.theory_id}: {result.get("diagnostic")}')
            return result

        complete_res = run_stage('complete', checker._check, complete_src, 'Complete_' + stem)
        audit_res = run_stage('audit', checker.audit_complete_theory, graph, proofs)

        all_theories = [*provider_theories, stem]
        seal_build = run_stage('sealed_build', checker.build_sealed_session, all_theories)
        run_stage('provider_build', checker.build_generated_session, all_theories)

        raw_evidence = {
            'source_text': published_src,
            'source_hash': digest(published_src),
            'complete': complete_res,
            'dependencies': audit_res,
            'build': seal_build,
            'impact': {'verdict': 'pass', 'theory': workspace.theory_id, 'graph_revision': graph['revision']},
        }
        bound_evidence = bind_seal(state, raw_evidence, checker)
        seal_id = 'theory-seal:' + digest(bound_evidence)[:20]
        sealed_state = deepcopy(state)
        sealed_state['status'] = 'sealed'
        sealed_state['seal_id'] = seal_id
        validate_seal(sealed_state, bound_evidence)

        seal_path = workspace.root / 'seal-certificate.json'
        durable(seal_path, {'seal_id': seal_id, 'sealed_state': sealed_state, 'seal_evidence': bound_evidence})
        if archive:
            workspace.seal_and_archive()
        return {
            'theory_id': workspace.theory_id,
            'commit_id': head_commit_id,
            'accepted_revisions': dict(workspace.meta['accepted_revisions']),
            'seal_id': seal_id,
            'checkpoint_theory': stem,
            'import_name': f'Generated_Refine.{stem}',
            'published_source': published_src,
            'sealed_state': sealed_state,
            'seal_evidence': bound_evidence,
            'seal_path': str(seal_path),
            'heaps_dir': str(workspace.heaps_dir),
            'root_content': (checker.generated_dir / 'ROOT').read_text(encoding='utf-8'),
            'source_files': {
                t: (checker.generated_dir / f'{t}.thy').read_text(encoding='utf-8')
                for t in all_theories
            },
        }
    finally:
        CURRENT_RESOURCES.reset(marker)


class ManagementHooks:
    """Narrow control-plane interface invoked by TheoryAgentHarness."""

    def request_import(self, *, consumer_workspace: TheoryWorkspace, lease_epoch: int,
                       provider_theory: str, seal_id: str, expected_context_revision: int,
                       reason: str = '') -> dict:
        raise NotImplementedError

    def propose_migrate_spec(self, *, source_workspace: TheoryWorkspace, lease_epoch: int,
                             spec_id: str, target_theory: str, reason: str = '') -> dict:
        raise NotImplementedError

    def on_yield(self, *, workspace: TheoryWorkspace, checkpoint: dict) -> dict:
        return {'status': 'suspended', 'checkpoint_id': checkpoint['checkpoint_id']}

    def request_seal(self, *, workspace: TheoryWorkspace, lease_epoch: int,
                     source_sha256: str) -> dict:
        raise NotImplementedError


class StubManagementHooks(ManagementHooks):
    """Test & single-campaign Management adapter enforcing DAG acyclicity and real Isabelle seals."""

    def __init__(self, library: ProofLibrary, workspaces: dict[str, TheoryWorkspace] | None = None,
                 *, custom_sealer=None):
        self.library = library
        self.workspaces = dict(workspaces or {})
        self.seals_by_id = {}  # seal_id -> seal_record
        self.seals_by_theory = {}  # theory_id -> seal_record
        self.import_graph = {}  # consumer_theory -> set(provider_theories)
        self.custom_sealer = custom_sealer

    def register_workspace(self, workspace: TheoryWorkspace):
        self.workspaces[workspace.theory_id] = workspace
        self.library.attach_workspace(workspace)
        self.import_graph.setdefault(workspace.theory_id, set())

    def register_seal_record(self, seal_record: dict):
        self.seals_by_id[seal_record['seal_id']] = seal_record
        self.seals_by_theory[seal_record['theory_id']] = seal_record
        self.library.index_certified_export(seal_record)

    def request_seal(self, *, workspace: TheoryWorkspace, lease_epoch: int,
                     source_sha256: str) -> dict:
        with workspace._lock:
            workspace._assert_lease(lease_epoch)
            store, _ = workspace._store()
            _ = store.checked_source(source_sha256)
            state = workspace.journal.replay(repair=False) or {}
            bound_providers = [
                self.seals_by_id[b['seal_id']]
                for b in state.get('context_provider_bindings', ())
                if b.get('seal_id') in self.seals_by_id
            ]
        sealer = self.custom_sealer or seal_theory_with_isabelle
        seal_record = sealer(workspace, provider_records=bound_providers)
        self.register_seal_record(seal_record)
        return {
            'status': 'sealed',
            'theory_id': workspace.theory_id,
            'seal_id': seal_record['seal_id'],
            'import_name': seal_record['import_name'],
        }

    def request_import(self, *, consumer_workspace: TheoryWorkspace, lease_epoch: int,
                       provider_theory: str, seal_id: str, expected_context_revision: int,
                       reason: str = '') -> dict:
        with consumer_workspace._lock:
            consumer_workspace._assert_lease(lease_epoch)
        seal_rec = self.seals_by_id.get(seal_id)
        if seal_rec is None or seal_rec['theory_id'] != provider_theory:
            raise ValueError(f'Unknown or mismatched certified seal_id {seal_id} for provider {provider_theory}')
        live_graph = {
            k: set(v) for k, v in self.library._current_import_graph().items()
        }
        for k, v in self.import_graph.items():
            live_graph.setdefault(k, set()).update(v)
        if would_introduce_import_cycle(
            live_graph, consumer_theory=consumer_workspace.theory_id, provider_theory=provider_theory
        ):
            raise ValueError(f'Importing {provider_theory} into {consumer_workspace.theory_id} would form a cycle')

        # Collect transitive provider source files in topological order + rebuild combined Generated_Refine if needed
        existing_state = consumer_workspace.journal.replay(repair=False) or {}
        existing_Provider_seals = [
            self.seals_by_id[b['seal_id']]
            for b in existing_state.get('context_provider_bindings', ())
            if b.get('seal_id') in self.seals_by_id
        ]
        merged_sources = {}
        ordered_theories = []
        for srec in [*existing_Provider_seals, seal_rec]:
            for tname, tsrc in (srec.get('source_files') or {}).items():
                if tname not in merged_sources:
                    merged_sources[tname] = tsrc
                    ordered_theories.append(tname)

        heaps_dir = Path(seal_rec['heaps_dir']) if seal_rec.get('heaps_dir') else None
        root_content = seal_rec.get('root_content')

        # If consumer imports multiple distinct providers, build combined Generated_Refine in consumer's checker!
        if len(existing_Provider_seals) >= 1 and heaps_dir is not None:
            for tname, tsrc in merged_sources.items():
                (consumer_workspace.checker.generated_dir / f'{tname}.thy').write_text(tsrc, encoding='utf-8')
            marker = CURRENT_RESOURCES.set(consumer_workspace.pool.resources)
            try:
                b_res = consumer_workspace.checker.build_generated_session(ordered_theories)
                if b_res.get('verdict') != 'green':
                    raise RuntimeError(f'Combined provider build failed: {b_res.get("diagnostic")}')
            finally:
                CURRENT_RESOURCES.reset(marker)
            heaps_dir = None  # Already built directly into consumer_workspace.heaps_dir!
            root_content = (consumer_workspace.checker.generated_dir / 'ROOT').read_text(encoding='utf-8')

        applied = consumer_workspace.apply_certified_import(
            provider_theory=provider_theory,
            checkpoint_theory=seal_rec['checkpoint_theory'],
            seal_id=seal_id,
            provider_commit_id=seal_rec['commit_id'],
            expected_context_revision=expected_context_revision,
            provider_source_files=merged_sources,
            provider_root_content=root_content,
            provider_heaps_dir=heaps_dir,
        )
        self.import_graph.setdefault(consumer_workspace.theory_id, set()).add(provider_theory)
        return applied

    def propose_migrate_spec(self, *, source_workspace: TheoryWorkspace, lease_epoch: int,
                             spec_id: str, target_theory: str, reason: str = '') -> dict:
        with source_workspace._lock:
            source_workspace._assert_lease(lease_epoch)
        dst = self.workspaces.get(target_theory)
        if dst is None:
            raise ValueError(f'Unknown migration target_theory: {target_theory}')
        return migrate_unstarted_spec(source_workspace, dst, spec_id)


class TheoryAgentHarness:
    """Server-side dispatcher binding one leased `TheorySession` to Construction, Library, and Management."""

    def __init__(self, session: TheorySession, *, library: ProofLibrary,
                 management: ManagementHooks, policy: str = 'structured_library',
                 agent_workdir: Path | None = None, max_tool_calls: int = 400,
                 clock=time.monotonic):
        if policy not in POLICIES:
            raise ValueError(f'Unsupported Library policy: {policy}')
        self.session = session
        self.workspace = session.workspace
        self.library = library
        self.management = management
        self.policy = policy
        self.max_tool_calls = int(max_tool_calls)
        self._clock = clock
        self.waiting_checker_seconds = 0.0
        self._active_native_waits = 0
        self._native_wait_started = 0.0
        self.agent_workdir = Path(agent_workdir).resolve() if agent_workdir else None
        if self.agent_workdir is not None:
            self.agent_workdir.mkdir(parents=True, exist_ok=True)
        self.library.attach_workspace(self.workspace)
        self._metrics_lock = threading.Lock()
        self._requests = OrderedDict()
        self._request_limit = 256
        self.spec_targets = set()
        self.budget_warnings = ()
        self._request_lock = threading.Lock()
        self._work_seen = set()
        self.call_metrics = deque(maxlen=256)  # bounded ring buffer for recent telemetry
        self._total_calls = 0
        self._error_calls = 0
        self._non_native_calls = 0
        self._non_native_ms_sum = 0.0
        self._max_non_native_ms = 0.0
        self._max_response_chars = 0

    @contextmanager
    def track_native_wait(self):
        """Accumulate the non-overlapping set-union duration of concurrent native waits."""
        with self._metrics_lock:
            now = self._clock()
            if self._active_native_waits > 0:
                self.waiting_checker_seconds += max(0.0, now - self._native_wait_started)
            self._native_wait_started = now
            self._active_native_waits += 1
        try:
            yield
        finally:
            with self._metrics_lock:
                now = self._clock()
                if self._active_native_waits > 0:
                    self.waiting_checker_seconds += max(0.0, now - self._native_wait_started)
                    self._native_wait_started = now
                    self._active_native_waits -= 1

    def snapshot_waiting_checker_seconds(self) -> float:
        with self._metrics_lock:
            total = self.waiting_checker_seconds
            if self._active_native_waits > 0:
                total += max(0.0, self._clock() - self._native_wait_started)
            return total

    def install_tool_script(self, target_dir: Path | None = None) -> Path:
        dest_dir = Path(target_dir or self.agent_workdir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        tool_src = Path(__file__).with_name('agent_tools.py')
        tool_dst = dest_dir / 'tool.py'
        shutil.copy2(tool_src, tool_dst)
        return tool_dst

    def _execute_once(self, action, params):
        from concurrent.futures import Future
        request_id = params['request_id']
        if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
            raise ValueError('Invalid request_id')
        checksum = digest([action, params])
        with self._request_lock:
            existing = self._requests.get(request_id)
            if existing is not None:
                if existing[0] != checksum:
                    raise ValueError('Conflicting request_id payload')
                self._requests.move_to_end(request_id)
            elif len(self._requests) >= self._request_limit:
                victim = next((key for key, (_, f) in self._requests.items() if f is None or f.done()), None)
                if victim is None:
                    raise ReservedByPendingCheckError('Too many concurrent requests')
                del self._requests[victim]
            prior = existing[1] if existing else None
            if prior is None:
                result = Future()
                self._requests[request_id] = (checksum, result)
        if prior is not None:
            return deepcopy(prior.result())
        try:
            data = self._dispatch(action, params)
            result.set_result(deepcopy(data))
            return data
        except BaseException as exc:
            with self._request_lock:
                result.set_exception(exc)
                if isinstance(exc, (ReservedByPendingCheckError, TimeoutError, BlockingIOError)):
                    # Existing waiters observe this attempt. A retry keeps the payload binding.
                    self._requests[request_id] = (checksum, None)
            raise

    def work_progress(self):
        with self._metrics_lock:
            return len(self._work_seen)

    def worker_busy(self):
        # Ordinary RPCs (including denied reservations) cannot extend the lease.
        with self._metrics_lock:
            if self._active_native_waits:
                return True
        return self.workspace.native_work_active()

    def _observe_work(self, action, params, data):
        # Fingerprint semantic results, excluding task IDs, timings and request
        # IDs. Replaying a cached edit or alternating old diagnostics is idle.
        if action in ('edit_proof', 'edit_proofs', 'add_helper'):
            sha = data.get('source_sha256')
            if not sha or sha == params.get('base_sha256'):
                return
            evidence = ('draft', sha)
        elif action in ('check_probe', 'check_sketch'):
            evidence = (action, data['target_entry_id'], data['status'],
                        data.get('source_sha256'), data.get('diagnostic'),
                        data.get('remaining_goals'), data.get('conditional_closed'))
        elif action == 'wait_check':
            rows = [(row['entry_id'], row['verdict'], row['status'], row.get('diagnostic'))
                    for row in data['entry_results'] if row['verdict'] != 'not_checked']
            if not rows and not data['new_green'] and not data.get('diagnostic'):
                return
            evidence = (action, rows, data['new_green'], data.get('diagnostic'))
        else:
            return
        fingerprint = digest(evidence)
        with self._metrics_lock:
            self._work_seen.add(fingerprint)

    def handle(self, request: dict, *, after_send=None) -> dict:
        t0 = self._clock()
        action = (request or {}).get('action')
        params = (request or {}).get('params') or {}
        if not isinstance(params, dict):
            return {'ok': False, 'error_type': 'ValueError', 'error': 'params must be a JSON object'}
        try:
            with self._metrics_lock:
                call_index = self._total_calls + 1
            if self.max_tool_calls > 0 and call_index > self.max_tool_calls and action not in {
                    'yield_theory', 'request_seal', 'import_status'}:
                raise RuntimeError(
                    f'Dispatch tool-call cap ({self.max_tool_calls}) reached; call yield_theory or request_seal'
                )
            if getattr(self.management, 'pausing', False) and action not in ('yield_theory', 'wait_check', 'import_status'):
                raise RuntimeError('Campaign paused. Call yield_theory and end this turn immediately.')
            metrics = getattr(self.management, 'telemetry', None)
            native = (metrics.observe(action, self.workspace.theory_id, self.session.worker_id)
                      if metrics and action in ('check_sketch','check_probe','request_import','propose_migrate_spec','lib_query')
                      else nullcontext())
            with observe_native_wait(self.track_native_wait), native:
                if action == 'request_import' and params.get('background'):
                    # Persistent request receipts supersede the per-dispatch Future cache.
                    data = self._dispatch(action, params)
                elif 'request_id' in params and action in {
                        'request_import', 'request_seal', 'propose_migrate_spec', 'yield_theory',
                        'edit_proof', 'edit_proofs', 'add_helper', 'submit_check', 'propose_generalization'}:
                    data = self._execute_once(action, params)
                else:
                    data = self._dispatch(action, params, after_send=after_send)
            if action in {'read_entry', 'lib_query', 'edit_proof', 'edit_proofs', 'add_helper',
                          'check_sketch', 'check_probe', 'submit_check'}:
                if action == 'submit_check':
                    entries = data['selected_ids']
                elif action == 'edit_proofs':
                    entries = [e['entry_id'] for e in params['edits']]
                elif action == 'add_helper':
                    entries = params['intended_consumers']
                else:
                    entries = [params['target_entry_id' if action in ('check_sketch', 'check_probe') else 'entry_id']]
                with self.workspace._lock:
                    meta = self.workspace.meta
                    for key in entries:
                        if key in meta['spec_status']:
                            self.spec_targets.add(key)
                        else:
                            helper = meta['consumption_ledger']['helpers'].get(key, {})
                            self.spec_targets.update(helper.get('intended_consumers', ()))
            self._observe_work(action, params, data)
            resp = {'ok': True, 'action': action, 'data': data}
            warnings = list(self.budget_warnings)
            if self.max_tool_calls > 0 and call_index >= int(self.max_tool_calls * 0.85):
                warnings.append('dispatch_tool_calls_near_limit')
            if warnings:
                resp['budget_warnings'] = warnings
        except (
            StaleLeaseError,
            StaleOwnershipError,
            ReservedByPendingCheckError,
            MigrationRejectedError,
            OSError,
            sqlite3.Error,
            TypeError,
            ValueError,
            KeyError,
            RuntimeError,
        ) as exc:
            if isinstance(exc, (OSError, sqlite3.Error)) and hasattr(self.management, 'handle_storage_error'):
                self.management.handle_storage_error(exc)
            resp = {
                'ok': False,
                'action': action,
                'error_type': type(exc).__name__,
                'error': str(exc),
            }
        elapsed_s = self._clock() - t0
        elapsed_ms = round(elapsed_s * 1000.0, 3)
        is_native_call = (
            action in {'wait_check', 'check_sketch', 'check_probe', 'request_import'}
            or (action == 'lib_query' and bool(params.get('native_rerank', False)))
        )
        resp_chars = len(json.dumps(resp, ensure_ascii=False))
        if action in {'lib_query', 'lib_expand', 'lib_new_since'} and resp.get('ok'):
            self.workspace.record_retrieval_delivery(chars=resp_chars)
        with self._metrics_lock:
            self._total_calls += 1
            if not resp.get('ok', False):
                self._error_calls += 1
            if not is_native_call:
                self._non_native_calls += 1
                self._non_native_ms_sum += elapsed_ms
                if elapsed_ms > self._max_non_native_ms:
                    self._max_non_native_ms = elapsed_ms
            if resp_chars > self._max_response_chars:
                self._max_response_chars = resp_chars
            self.call_metrics.append({
                'action': action,
                'ok': resp.get('ok', False),
                'elapsed_ms': elapsed_ms,
                'response_chars': resp_chars,
            })
        telemetry = getattr(self.management, 'telemetry', None)
        if telemetry:
            telemetry.tool(self, action, params, resp, elapsed_ms, resp_chars)
        return resp

    def health_summary(self) -> dict:
        with self._metrics_lock:
            rows = list(self.call_metrics)
            total_calls = self._total_calls
            error_calls = self._error_calls
            avg_non_native_ms = round(self._non_native_ms_sum / max(1, self._non_native_calls), 3)
            max_non_native_ms = self._max_non_native_ms
            max_chars = self._max_response_chars
        return {
            'theory_id': self.workspace.theory_id,
            'lease_epoch': self.session.lease_epoch,
            'policy': self.policy,
            'total_calls': total_calls,
            'error_calls': error_calls,
            'avg_non_native_latency_ms': avg_non_native_ms,
            'max_non_native_latency_ms': max_non_native_ms,
            'max_response_chars': max_chars,
            'recent_calls': rows,
            'calls': rows,
        }

    def _assert_active_session_for_read(self):
        with self.workspace._lock:
            self.workspace._assert_lease(self.session.lease_epoch)

    def _dispatch(self, action: str, params: dict, *, after_send=None):
        # ---------------- Port 1: Construction ----------------
        if action == 'summary':
            self._assert_active_session_for_read()
            brief = build_resume_brief(self.workspace, self.library)
            if self.session.waiting_consumers:
                brief['waiting_consumers'] = self.session.waiting_consumers[:12]
            return brief

        if action == 'read_entry':
            self._assert_active_session_for_read()
            entry_id = params['entry_id']
            info = self.session.read_entry(entry_id)
            doc_sha = self.workspace.current_draft_sha256()
            info['retrieval_working_set'] = self.workspace.get_retrieval_working_set(
                entry_id=entry_id, draft_source_sha256=doc_sha
            )
            return info

        if action == 'edit_proof':
            return self.session.edit_proof(
                params['entry_id'],
                params['proof_body'],
                base_sha256=params['base_sha256'],
                ownership_revision=params.get('ownership_revision'),
                cost_tokens=int(params.get('cost_tokens', 0)),
                adapted_from=params.get('adapted_from'),
            )

        if action == 'edit_proofs':
            return self.session.edit_proofs(
                params['edits'],
                base_sha256=params['base_sha256'],
                ownership_revision=params.get('ownership_revision'),
                cost_tokens=int(params.get('cost_tokens', 0)),
                adapted_from=params.get('adapted_from'),
            )

        if action == 'add_helper':
            return self.session.add_helper(
                helper_id=params['helper_id'],
                statement=params['statement'],
                intended_consumers=params['intended_consumers'],
                context=params.get('context'),
                proof_body=params.get('proof_body', 'oops'),
                before_entry_id=params.get('before_entry_id'),
                generalized_from=params.get('generalized_from'),
                adapted_from=params.get('adapted_from'),
                base_sha256=params['base_sha256'],
                ownership_revision=params.get('ownership_revision'),
                cost_tokens=int(params.get('cost_tokens', 0)),
            )

        if action == 'check_probe':
            res = self.session.check_probe(
                target_entry_id=params['target_entry_id'], source_sha256=params.get('source_sha256'),
                timeout_seconds=params.get('timeout_seconds', 15))
            check = res.get('check') or {}
            proof_state = check.get('native_proof_state_full') or {}
            goals = proof_state.get('goals') or []
            return dict(status=res['status'], target_entry_id=res['target_entry_id'],
                        source_sha256=res['source_sha256'], origin=proof_state.get('origin'),
                        wall_ms=res['wall_ms'], publishable=False, local_green_granted=False,
                        diagnostic=_compact_diagnostic(check.get('diagnostic') or ''),
                        remaining_goals=[str(goal)[:500] for goal in goals[:4]])

        if action == 'check_sketch':
            res = self.session.check_sketch(
                target_entry_id=params['target_entry_id'],
                helper_ids=params['helper_ids'],
                source_sha256=params.get('source_sha256'),
            )
            return {
                'status': res['status'],
                'conditional_closed': res['conditional_closed'],
                'target_entry_id': res['target_entry_id'],
                'admitted_helper_ids': res['admitted_helper_ids'],
                'wall_ms': res['wall_ms'],
                'diagnostic': _compact_diagnostic((res.get('check') or {}).get('diagnostic', '')),
            }

        if action == 'submit_check':
            return self.session.submit_check(
                params.get('entry_ids'),
                source_sha256=params.get('source_sha256'),
                ownership_revision=params.get('ownership_revision'),
            )

        if action == 'wait_check':
            self._assert_active_session_for_read()
            task_id = params['task_id']
            try:
                raw = self.session.wait_check(task_id, timeout=float(params.get('timeout', 180.0)))
            except TimeoutError:
                events = self.workspace.pool.snapshot_events()
                last = next((e for e in reversed(events) if e['task_id'] == task_id), {})
                progress = last.get('progress') or {}
                return dict(task_id=task_id, task_status='still_running', entry_results=[],
                            new_green=[], stage=progress.get('stage') or last.get('event', 'queued'),
                            line=progress.get('line'), command=progress.get('command'))
            res = raw.get('result') or {}
            compact_entries = []
            for item in res.get('entry_results', ()):
                row = {
                    'entry_id': item['entry_id'],
                    'name': item['name'],
                    'verdict': item['verdict'],
                    'accepted': item['accepted'],
                    'status': item['status'],
                    'proof_revision_id': item.get('proof_revision_id'),
                }
                if not item.get('accepted') and item.get('verdict') != 'not_checked':
                    row['diagnostic'] = _compact_diagnostic(item.get('diagnostic', ''))
                    if item.get('observation_ref'):
                        row['observation_ref'] = item['observation_ref']
                    # Record isolated failure experience automatically
                    self._record_check_failure(item)
                compact_entries.append(row)
            return {
                'task_id': raw['task_id'],
                'task_status': raw['status'],
                'error_type': raw.get('error_type'),
                'diagnostic': _compact_diagnostic(raw.get('diagnostic', '')) if raw['status'] != 'completed' else '',
                'new_green': res.get('new_green', []),
                'entry_results': compact_entries,
            }

        # ---------------- Port 2: Proof Library ----------------
        if action == 'lib_query':
            self._assert_active_session_for_read()
            entry_id = params['entry_id']
            out = self.library.query(
                self.workspace,
                entry_id=entry_id,
                purpose=params.get('purpose', 'all'),
                observation_ref=params.get('observation_ref'),
                candidate_statement=params.get('candidate_statement'),
                source_helper_id=params.get('source_helper_id'),
                page=int(params.get('page', 1)),
                page_size=int(params.get('page_size', 8)),
                policy=self.policy,
                native_rerank=bool(params.get('native_rerank', False)),
                lease_epoch=self.session.lease_epoch,
            )
            doc_sha = self.workspace.current_draft_sha256()
            ws_mem = self.workspace.get_retrieval_working_set(
                entry_id=entry_id, draft_source_sha256=doc_sha
            )
            seen_ids = {c['artifact_id'] for c in ws_mem.get('recalled_cards', ()) if isinstance(c, dict)}
            for card in out.get('cards', ()):
                aid = card.get('artifact_id')
                if aid and aid not in seen_ids:
                    ws_mem.setdefault('recalled_cards', []).append({
                        'artifact_id': aid,
                        'name': card.get('name'),
                        'usage_mode': card.get('usage_mode'),
                    })
                    seen_ids.add(aid)
            if len(ws_mem.get('recalled_cards', ())) > 24:
                ws_mem['recalled_cards'] = ws_mem['recalled_cards'][-24:]
            self.session.save_retrieval_working_set(entry_id, doc_sha, ws_mem)
            return out

        if action == 'lib_expand':
            self._assert_active_session_for_read()
            consumer_entry_id = params.get('entry_id')
            out = self.library.expand(
                self.workspace,
                artifact_id=params['artifact_id'],
                fields=params.get('fields', ('statement', 'context', 'proof_body', 'dependencies')),
                policy=self.policy,
                consumer_entry_id=consumer_entry_id,
            )
            if consumer_entry_id:
                doc_sha = self.workspace.current_draft_sha256()
                ws_mem = self.workspace.get_retrieval_working_set(
                    entry_id=consumer_entry_id, draft_source_sha256=doc_sha
                )
                exp_list = ws_mem.setdefault('expanded_refs', [])
                if params['artifact_id'] not in exp_list:
                    exp_list.append(params['artifact_id'])
                if len(exp_list) > 24:
                    ws_mem['expanded_refs'] = exp_list[-24:]
                self.session.save_retrieval_working_set(consumer_entry_id, doc_sha, ws_mem)
            return out

        if action == 'lib_new_since':
            return self.library.query_since(
                self.workspace,
                lease_epoch=self.session.lease_epoch,
                window_id=params.get('window_id'),
                page=int(params.get('page', 1)),
                page_size=int(params.get('page_size', 10)),
                ack=bool(params.get('ack', False)),
                after_send=after_send,
                policy=self.policy,
            )

        if action == 'propose_generalization':
            self._assert_active_session_for_read()
            return self.library.register_generalization_candidate(
                theory_id=self.workspace.theory_id,
                helper_id=params['helper_id'],
                helper_name=params['helper_name'],
                statement=params['statement'],
                context=params.get('context'),
                source_helper_id=params.get('source_helper_id'),
                parameterized=params.get('parameterized'),
                retained_assumptions=params.get('retained_assumptions'),
                intended_consumers=params.get('intended_consumers'),
            )

        # ---------------- Port 3: Management ----------------
        if action == 'import_status':
            if not hasattr(self.management, 'import_status'):
                raise ValueError('Background imports require Campaign management')
            return self.management.import_status(self.workspace, params['request_id'])

        if action == 'request_import':
            options = {}
            if params.get('background'):
                if params['background'] is not True or not hasattr(self.management, 'import_status'):
                    raise ValueError('Background imports require Campaign management and background=true')
                options = dict(background=True, request_id=params.get('request_id'))
            return self.management.request_import(
                consumer_workspace=self.workspace,
                lease_epoch=self.session.lease_epoch,
                provider_theory=params['provider_theory'],
                seal_id=params['seal_id'],
                expected_context_revision=int(params['expected_context_revision']),
                reason=params.get('reason', ''),
                **options,
            )

        if action == 'propose_migrate_spec':
            return self.management.propose_migrate_spec(
                source_workspace=self.workspace,
                lease_epoch=self.session.lease_epoch,
                spec_id=params['spec_id'],
                target_theory=params['target_theory'],
                reason=params.get('reason', ''),
            )

        if action == 'yield_theory':
            for key in ('waiting_for_theories', 'waiting_for_artifacts'):
                if key in params and (not isinstance(params[key], list) or
                                      not all(isinstance(x, str) and x for x in params[key])):
                    raise ValueError('Expected list of nonempty ids for ' + key)
            if params.get('wait_mode', 'all') not in ('any', 'all'):
                raise ValueError('Invalid wait mode')
            waiting = {}
            for key in ('waiting_for_theories', 'waiting_for_artifacts'):
                if params.get(key):
                    waiting[key] = list(dict.fromkeys(params[key]))
            if waiting:
                waiting['wait_mode'] = params.get('wait_mode', 'all')
            if (params.get('drain_mode', 'wait') == 'wait'
                    and getattr(self.management, 'background_drains', False)
                    and self.workspace.defer_yield(self.session.lease_epoch,
                            params.get('summary', 'Voluntary Theory yield'), params.get('obstacles'), waiting=waiting)):
                return {'status': 'draining', 'checkpoint': None}
            ckpt = self.session.yield_theory(
                params.get('summary', 'Voluntary Theory yield'),
                library_cursor=params.get('library_cursor'),
                obstacles=params.get('obstacles'),
                drain_mode=params.get('drain_mode', 'wait'),
                waiting=waiting,
            )
            mgmt_ack = self.management.on_yield(workspace=self.workspace, checkpoint=ckpt)
            return {'checkpoint': ckpt, 'management': mgmt_ack}

        if action == 'request_seal':
            return self.management.request_seal(
                workspace=self.workspace,
                lease_epoch=self.session.lease_epoch,
                source_sha256=params['source_sha256'],
            )

        raise ValueError(f'Unsupported TheoryAgentHarness action: {action!r}')

    def _record_check_failure(self, item: dict):
        try:
            obs = item.get('observation_ref') or {}
            status = item.get('status', '')
            verdict = item.get('verdict', '')
            if status == 'retryable_native_timeout' or 'TIMEOUT' in (item.get('diagnostic') or ''):
                fclass = 'timeout'
            elif verdict == 'infrastructure_error':
                fclass = 'environment_error'
            else:
                fclass = 'proof_blocked'
            residuals = []
            ev_path = item.get('evidence_path')
            if ev_path and Path(ev_path).is_file():
                from regen.infrastructure.incremental_log import read_artifact
                ev = read_artifact(Path(ev_path))
                pstate = ((ev.get('check') or {}).get('native_proof_state_full')) or {}
                residuals = list(pstate.get('goals') or [])[:5]
            sum_view = self.workspace.summary_view()
            self.library.record_failure_experience(
                theory_id=self.workspace.theory_id,
                entry_id=item['entry_id'],
                context_revision=int(obs.get('context_revision', sum_view['context_revision'])),
                imports=sum_view['committed_imports'],
                failure_class=fclass,
                residual_goals=residuals,
                diagnostic_summary=_compact_diagnostic(item.get('diagnostic', '')),
                task_id=obs.get('task_id'),
                source_sha256=obs.get('source_sha256'),
            )
        except Exception:
            pass


class _ThreadedUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    # Do not hand a Theory to the next process while an old RPC is still active.
    daemon_threads = False

    def server_close(self):
        sock_file = Path(str(self.server_address)) if self.server_address else None
        super().server_close()
        if sock_file is not None and sock_file.exists():
            sock_file.unlink(missing_ok=True)


def start_theory_service(harness: TheoryAgentHarness, api_dir: Path,
                         *, socket_name: str = 'theory.sock'):
    """Launch a background UNIX-domain socket service bound to `harness`."""
    api_dir = Path(api_dir).resolve()
    api_dir.mkdir(parents=True, exist_ok=True)
    sock_path = api_dir / socket_name
    if sock_path.exists():
        sock_path.unlink()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            after_send = []
            self.connection.settimeout(15)
            raw = self.rfile.readline(2_000_002)
            if not raw:
                return
            try:
                if len(raw) > 2_000_000 or not raw.endswith(b'\n'):
                    raise ValueError('Request payload exceeds 2MB newline-delimited JSON limit')
                req = json.loads(raw.decode('utf-8'))
                resp = harness.handle(req, after_send=after_send)
            except Exception as exc:
                resp = {'ok': False, 'error_type': type(exc).__name__, 'error': str(exc)}
            try:
                self.wfile.write(json.dumps(resp, ensure_ascii=False).encode('utf-8') + b'\n')
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                telemetry = getattr(harness.management, 'telemetry', None)
                if telemetry:
                    data = resp.get('data')
                    telemetry.emit('rpc_reply_lost', harness.workspace.theory_id, harness.session.worker_id,
                                   action=resp.get('action'),
                                   request_id=data.get('request_id') if isinstance(data, dict) else None)
                return
            if resp.get('ok'):
                for confirm in after_send:
                    confirm()

    server = _ThreadedUnixServer(str(sock_path), Handler)
    thread = threading.Thread(
        target=server.serve_forever,
        name=f'theory-harness-{harness.workspace.theory_id}',
        daemon=True,
    )
    thread.start()
    return server, thread, sock_path
