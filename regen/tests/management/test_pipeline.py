from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from regen.__main__ import main as regen_main, select_specs
from regen.checker._runtime_io import digest
from regen.checker.isabelle_node_checker import IsabelleChecker
from regen.construction.agent_harness import StubManagementHooks, TheoryAgentHarness
from regen.construction.workspace import NativeCheckerPool, TheoryWorkspace
from regen.infrastructure.model_isolation import ModelIsolation
from regen.infrastructure.provider_runtime import clean_runtime_arguments
from regen.library.engine import ProofLibrary
from regen.management.budget import Budget, utilization
from regen.management.campaign import Campaign
from regen.management.export import export_repository
from regen.management.model_worker import INSTRUCTION
from regen.management.pricing import planner_receipts, sol_estimate
from regen.management.workers import UsageStream, _classify_provider_error
from regen.tests.construction.test_theory_construction import _MockProofEvaluator, _mock_checker_factory
from regen.tests.management.fixtures import bundle


class PipelineTests(unittest.TestCase):
    def test_exact_scope_and_contract_id_disambiguation(self):
        rows = [{'name': name, 'contract_id': f'cid_{i}'} for i, name in enumerate(('foo', 'bar', 'bar'))]
        source = dict(contracts=rows, planning_input_id='full')
        scope = select_specs(source, ['foo'])
        self.assertEqual(scope['contracts'], rows[:1])
        self.assertNotEqual(scope['planning_input_id'], 'full')
        for names in (['bar'], ['foo', 'foo'], ['missing'], ['foo', 'cid_0']):
            with self.assertRaises(ValueError):
                select_specs(source, names)
        by_cid = select_specs(source, ['cid_2', 'foo'])
        self.assertEqual([c['contract_id'] for c in by_cid['contracts']], ['cid_0', 'cid_2'])

    def test_planner_receipts_shared_state_machine_catches_torn_second_turn(self):
        usage = dict(input_tokens=140189, cached_input_tokens=116736, output_tokens=630)
        self.assertEqual(sol_estimate(usage)['estimated_usd'], 0.0648796)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tdir = root / 'transcript'
            tdir.mkdir()
            nd1 = (json.dumps(dict(type='turn.completed', usage=usage)) + '\n').encode()
            (tdir / 'workspace-agent-000001.ndjson').write_bytes(nd1)
            (tdir / 'workspace-agent-000001.meta.json').write_text(json.dumps({
                'state': 'complete',
                'returncode': 0,
                'timed_out': False,
                'raw_sha256': hashlib.sha256(nd1).hexdigest(),
            }))
            rec_ok = planner_receipts(root, 'gpt-6.2-sol')
            self.assertTrue(rec_ok['receipts_complete'])
            self.assertTrue(rec_ok['price']['receipts_complete'])
            self.assertEqual(rec_ok['observed_usage']['input_tokens'], 140189)
            self.assertEqual(rec_ok['confirmed_usage']['input_tokens'], 140189)
            self.assertEqual(rec_ok['price']['estimated_usd'], 0.0648796)

        # Reproduction of Issue 5: single file with completed turn 1 + torn turn 2 + timed_out=true
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tdir = root / 'transcript'
            tdir.mkdir()
            torn = (
                json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 42, 'output_tokens': 0}})
                + '\n{"type":"turn.started"}\n{"type":"turn.compl'
            )
            (tdir / 'call-01.ndjson').write_text(torn)
            (tdir / 'call-01.meta.json').write_text(json.dumps({'state': 'failed', 'returncode': 124, 'timed_out': True}))
            rec = planner_receipts(root, 'gpt-6.2-sol')
            self.assertEqual(rec['launched_calls'], 1)
            self.assertEqual(rec['completed_turns'], 1)
            self.assertFalse(rec['receipts_complete'])
            self.assertFalse(rec['price']['receipts_complete'])
            self.assertEqual(rec['observed_usage']['input_tokens'], 42)
            self.assertEqual(rec['confirmed_usage']['input_tokens'], 0)
            self.assertEqual(rec['price']['confirmed_usd'], 0.0)

    def test_limit_survives_resume_and_atomic_multiworker_reservation(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(2):
                b = Budget(Path(td), {'max_dispatches': 1})
                try:
                    if i == 0:
                        b.begin('x', 'A')
                        b.finish('x', {'input_tokens': 1})
                    with self.assertRaises(RuntimeError):
                        b.begin('y', 'B')
                    self.assertFalse(b.exhausted())
                finally:
                    b.close()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = bundle(root, {'A': ['a'], 'B': ['b'], 'C': ['c']})
            ev = _MockProofEvaluator()
            with Campaign(root / 'run', plan, _mock_checker_factory(ev),
                          workers=4, limits={'max_dispatches': 1}) as c:
                h1 = c.dispatch(reserve_budget=True)
                self.assertIsNotNone(h1)
                h2 = c.dispatch(reserve_budget=True)
                self.assertIsNone(h2)
                self.assertEqual(c.scheduler.blocked.get('B'), 'max_dispatches')
                self.assertEqual(c.scheduler.blocked.get('C'), 'max_dispatches')
                c.budget.finish(h1.session.worker_id, {'input_tokens': 5})
                c.finish(h1)

    def test_pre_spawn_failure_recovers_reserved_budget_cleanly(self):
        # Reproduction of Issue 3: start_theory_service failure after dispatch(reserve_budget=True)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = bundle(root, {'A': ['a']})
            ev = _MockProofEvaluator()
            with patch('regen.management.workers.start_theory_service', side_effect=OSError('socket bind failed')):
                with Campaign(root / 'run', plan, _mock_checker_factory(ev),
                              workers=1, limits={'max_dispatches': 1}) as c:
                    res = c.run(['python', '-c', 'pass'], timeout=10)
                    self.assertEqual(res['status'], 'blocked', res)
                    self.assertIn('socket bind failed', res['reasons']['A'])
                    self.assertEqual(c.budget.pending(), [])
                    self.assertFalse(c.budget.dispatch_limit_reached())
            # Must allow direct resume without recover-close-tail and without burning max_dispatches=1!
            with Campaign(root / 'run', plan, _mock_checker_factory(ev),
                          resume=True, workers=1, limits={'max_dispatches': 1}) as c2:
                self.assertEqual(c2.budget.pending(), [])
                h = c2.dispatch(reserve_budget=True)
                self.assertIsNotNone(h)
                c2.budget.abort_unstarted(h.session.worker_id)
                c2.finish(h)

    def test_export_clean_v2_vs_legacy_v1_compatibility_contract(self):
        renderer = object.__new__(IsabelleChecker)
        renderer.imports = lambda: ['Intervaltree_Project_Base.Project_Input']
        renderer.base_session = 'Intervaltree_Project_Base'
        renderer.complete_context_policy = 'isolated-v1'
        graph = {
            'theory': 'Selected_Specs',
            'file_slot': 'Generated_01.thy',
            'execution_order': ['g1'],
            'accepted_order': ['g1'],
            'context_policy': 'committed-prefix-v1',
            'nodes': [{'id': 'g1', 'name': 'spec_symm', 'statement': 'lemma spec_symm: "True"', 'context': []}],
        }
        clean_thy = renderer.complete_source(graph, {'g1': 'by simp'})
        self.assertNotIn('REGEN_TIMING_', clean_thy)
        diag_thy = renderer._complete_theory_source(
            graph, {'g1': 'by simp'}, theory_name='Generated_01', diagnostic_markers=True
        )
        self.assertIn('REGEN_TIMING_START g1', diag_thy)

        # 1. Clean v2 seal exports by default with export_format == 'clean-v2'
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest = root / 'export_clean'
            build = dict(session='Generated_Refine', theories=['Generated_01'], verdict='green',
                         root_content='root', root_sha256=hashlib.sha256(b'root').hexdigest(),
                         source_files={'Generated_01': clean_thy})
            seal = dict(
                build=build,
                theories={'Selected_Specs': 'theory-seal:abc'},
                theory_files={
                    'Generated_01': {
                        'theory': 'Selected_Specs',
                        'seal_id': 'theory-seal:abc',
                        'source_hash': digest(clean_thy),
                    }
                },
                ownership={'g1': 'Selected_Specs'},
            )
            path = root / 'repository-seal.json'
            path.write_text(json.dumps(dict(seal, repository_seal=digest(seal))))
            out = export_repository(root, dest)
            self.assertEqual(out['export_format'], 'clean-v2')
            self.assertTrue(out['clean_sources'])
            self.assertTrue(out['theory_files_complete'])
            self.assertEqual((dest / 'Generated_01.thy').read_text(), clean_thy)
            manifest = json.loads((dest / 'export-manifest.json').read_text())
            self.assertEqual(manifest['export_format'], 'clean-v2')
            self.assertEqual(manifest['theory_files']['Generated_01']['theory'], 'Selected_Specs')
            with self.assertRaises(FileExistsError):
                export_repository(root, dest)
            path.write_text(path.read_text().replace('spec_symm', 'changed'))
            with self.assertRaises(ValueError):
                export_repository(root, root / 'bad')

        # 2. Reproduction of Issue 7: standalone legacy seal (timing markers + no theory_files)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            legacy_build = dict(
                session='Generated_Refine', theories=['Generated_01'], verdict='green',
                root_content='root', root_sha256=hashlib.sha256(b'root').hexdigest(),
                source_files={'Generated_01': diag_thy},
            )
            legacy_seal = dict(
                build=legacy_build,
                theories={'Selected_Specs': 'theory-seal:old'},
                ownership={'g1': 'Selected_Specs'},
            )
            (root / 'repository-seal.json').write_text(
                json.dumps(dict(legacy_seal, repository_seal=digest(legacy_seal)))
            )
            with self.assertRaisesRegex(ValueError, 'Legacy repository seal'):
                export_repository(root, root / 'rejected_default')
            out_legacy = export_repository(root, root / 'allowed_legacy', allow_legacy=True)
            self.assertEqual(out_legacy['export_format'], 'legacy-v1')
            self.assertFalse(out_legacy['clean_sources'])
            self.assertFalse(out_legacy['theory_files_complete'])
            # Must NOT strip REGEN_TIMING_* or break hash binding!
            self.assertEqual((root / 'allowed_legacy/Generated_01.thy').read_text(), diag_thy)
            legacy_manifest = json.loads((root / 'allowed_legacy/export-manifest.json').read_text())
            self.assertEqual(legacy_manifest['export_format'], 'legacy-v1')
            self.assertIn('timing_markers_present', legacy_manifest['legacy_reasons'])

    def test_strict_429_classification_reconnect_eof_and_close_grace(self):
        # 1. Reproduction of Issue 1: "network disconnected after 429 ms" & "Reconnecting... 1/5"
        self.assertIsNone(_classify_provider_error('network disconnected after 429 ms'))
        self.assertIsNone(_classify_provider_error(
            'Reconnecting... 1/5 (exceeded retry limit, last status: 429 Too Many Requests)'
        ))
        self.assertEqual(
            _classify_provider_error({'status': 429, 'error': {'code': 'rate_limit_exceeded'}}),
            'rate_limit',
        )
        self.assertEqual(
            _classify_provider_error('{"type":"error","status":400,"error":{"code":"model_not_found"}}'),
            'provider_rejected',
        )
        # Reconnecting diagnostic at EOF without turn.failed MUST stay open_turn (unconfirmed)!
        s_reconn = UsageStream()
        s_reconn.drain(io.BytesIO(
            b'{"type":"turn.started"}\n'
            b'{"type":"error","message":"Reconnecting... 1/5 (exceeded retry limit, last status: 429 Too Many Requests)"}\n'
        ), eof=True)
        self.assertTrue(s_reconn.open_turn)
        self.assertIsNone(s_reconn.zero_cost_failure_kind)

        # "network disconnected after 429 ms" even inside turn.failed MUST mark uncertain=True!
        s_net = UsageStream()
        s_net.drain(io.BytesIO(
            b'{"type":"turn.started"}\n'
            b'{"type":"turn.failed","error":{"message":"network disconnected after 429 ms"}}\n'
        ), eof=True)
        self.assertTrue(s_net.uncertain)
        self.assertIsNone(s_net.zero_cost_failure_kind)

        # Subsequent normal model activity after turn.failed cancels provider_abort_at and settles actual usage!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = bundle(root, {'A': ['a']})
            ev = _MockProofEvaluator()
            cmd_recover_in_process = ['python', '-c', """
import json, subprocess, time
print(json.dumps({'type': 'turn.started'}), flush=True)
print(json.dumps({'type': 'turn.failed', 'error': {'status': 429, 'error': {'code': 'rate_limit_exceeded'}}}), flush=True)
time.sleep(0.25)
print(json.dumps({'type': 'turn.started'}), flush=True)
time.sleep(1.3)
subprocess.check_output(['python', '/tool.py', 'yield_theory', '--payload', json.dumps({'summary': 'recovered after turn.failed'})])
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 20, 'output_tokens': 5}}), flush=True)
"""]
            with Campaign(root / 'run_cancel_abort', plan, _mock_checker_factory(ev),
                          workers=1, limits={'max_dispatches': 1}) as c:
                res = c.run(cmd_recover_in_process, timeout=15)
                self.assertEqual(res['status'], 'blocked', res)
                self.assertEqual(res['reasons'], {'A': 'max_dispatches'})
                self.assertEqual(c.budget.pending(), [])
                self.assertEqual(c.budget.tokens(), 25)

        # 2. Reproduction of Issue 2: Worker close_grace must NOT be truncated by dispatch timeout!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = bundle(root, {'A': ['a']})
            ev = _MockProofEvaluator()
            # Worker timeout is 2s, yield_theory happens immediately, usage arrives 3.2s later (< close_grace=15s).
            cmd_slow_receipt = ['python', '-c', """
import json, subprocess, time
print(json.dumps({'type': 'turn.started'}), flush=True)
subprocess.check_output(['python', '/tool.py', 'yield_theory', '--payload', json.dumps({'summary': 'Voluntary Theory yield'})])
time.sleep(3.2)
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 11, 'output_tokens': 4}}), flush=True)
"""]
            with Campaign(root / 'run_grace', plan, _mock_checker_factory(ev),
                          workers=1, worker_close_grace=15, limits={'max_dispatches': 1}) as c:
                res = c.run(cmd_slow_receipt, timeout=2)
                self.assertEqual(res['status'], 'blocked', res)
                self.assertEqual(res['reasons'], {'A': 'max_dispatches'})
                self.assertEqual(c.budget.pending(), [])
                self.assertEqual(c.budget.tokens(), 15)

    def test_persistent_nonblocking_429_retries_and_mid_turn_fail_closed(self):
        # 1. Reproduction of Issue 4: A hits 429 with 30s backoff, single worker immediately runs B without blocking,
        #    and retry count + identity persist across Campaign resume!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = bundle(root, {'A': ['a'], 'B': ['b']})
            ev = _MockProofEvaluator()
            cmd_a_429_b_ok = ['python', '-c', """
import json, subprocess
s = json.loads(subprocess.check_output(['python', '/tool.py', 'summary']))['data']
if s['theory_id'] == 'A':
    print(json.dumps({'type': 'turn.started'}), flush=True)
    print(json.dumps({'type': 'turn.failed', 'error': {'status': 429, 'error': {'code': 'rate_limit_exceeded'}}}), flush=True)
    raise SystemExit(1)
subprocess.check_output(['python', '/tool.py', 'read_entry', '--payload', json.dumps({'entry_id': s['open_ids'][0]})])
subprocess.check_output(['python', '/tool.py', 'yield_theory', '--payload', json.dumps({'summary': 'B ran immediately'})])
print(json.dumps({'type': 'turn.started'}), flush=True)
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 2}}), flush=True)
"""]
            t0 = time.monotonic()
            with Campaign(root / 'run429', plan, _mock_checker_factory(ev),
                          workers=1, rate_limit_retries=1, rate_limit_backoff=30.0,
                          rate_limit_max_backoff=30.0, limits={'max_dispatches': 1}) as c:
                res = c.run(cmd_a_429_b_ok, timeout=20)
                elapsed = time.monotonic() - t0
                # Worker did NOT sleep 30s waiting on A: B ran immediately and hit max_dispatches=1!
                self.assertLess(elapsed, 15.0)
                self.assertEqual(res['status'], 'blocked', res)
                self.assertEqual(c.budget.tokens('B'), 12)
                self.assertEqual(c.budget.pending(), [])

            # Changing rate_limit_retries on resume MUST fail identity check!
            with self.assertRaisesRegex(ValueError, 'Campaign identity changed'):
                Campaign(root / 'run429', plan, _mock_checker_factory(ev),
                         resume=True, workers=1, rate_limit_retries=5,
                         rate_limit_backoff=30.0, rate_limit_max_backoff=30.0,
                         limits={'max_dispatches': 1})

        # 2. Retry count survives crash/resume and cannot exceed rate_limit_retries across restarts
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = bundle(root, {'A': ['a']})
            ev = _MockProofEvaluator()
            cmd_always_429 = ['python', '-c', """
import json
print(json.dumps({'type': 'turn.started'}), flush=True)
print(json.dumps({'type': 'turn.failed', 'error': {'status': 429, 'error': {'code': 'rate_limit_exceeded'}}}), flush=True)
raise SystemExit(1)
"""]
            with Campaign(root / 'run_persist', plan, _mock_checker_factory(ev),
                          workers=1, rate_limit_retries=1, rate_limit_backoff=0.1,
                          rate_limit_max_backoff=0.2) as c:
                res = c.run(cmd_always_429, timeout=15)
                self.assertEqual(res['status'], 'blocked')
                self.assertIn('rate_limited', res['reasons']['A'])
                ops_before = c.budget.db.execute('SELECT count(*) FROM operations').fetchone()[0]
                self.assertEqual(ops_before, 2)  # 1 initial + 1 retry

            # On resume, A's exhausted rate_limit state is replayed from journal — zero extra requests fired!
            with Campaign(root / 'run_persist', plan, _mock_checker_factory(ev),
                          resume=True, workers=1, rate_limit_retries=1,
                          rate_limit_backoff=0.1, rate_limit_max_backoff=0.2) as c2:
                res2 = c2.run(cmd_always_429, timeout=15)
                self.assertEqual(res2['status'], 'blocked')
                ops_after = c2.budget.db.execute('SELECT count(*) FROM operations').fetchone()[0]
                self.assertEqual(ops_after, 2)

        # 3. Mid-turn failure AFTER billable item MUST still fail closed!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = bundle(root, {'A': ['a']})
            ev = _MockProofEvaluator()
            cmd_mid_crash = ['python', '-c', """
import json
print(json.dumps({'type': 'turn.started'}), flush=True)
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'working'}}), flush=True)
print(json.dumps({'type': 'turn.failed', 'error': {'status': 429, 'error': {'code': 'rate_limit_exceeded'}}}), flush=True)
raise SystemExit(1)
"""]
            with Campaign(root / 'runcrash', plan, _mock_checker_factory(ev), workers=1) as c:
                res = c.run(cmd_mid_crash, timeout=20)
                self.assertEqual(res['status'], 'partial')
                self.assertEqual(len(res['pending_usage']), 1)

    def test_controllable_clock_idle_ratio_nonoverlapping_wait_and_tool_cap(self):
        # 1. Reproduction of Issue 6A: 100s initialization, 1s worker execution, 50s post-gen seal/verify
        with tempfile.TemporaryDirectory() as td:
            now = [0.0]
            b = Budget(Path(td), {}, clock=lambda: now[0])
            try:
                now[0] = 100.0  # 100s initialization before first worker
                b.heartbeat(generation_active=True)
                b.begin('w1', 'A')
                now[0] = 101.0  # 1s worker run
                b.finish('w1', {'input_tokens': 10, 'output_tokens': 2}, waiting_checker=0.4)
                b.heartbeat(generation_active=False, seal_verify_active=True)
                now[0] = 151.0  # 50s background seal & final verification
                b.record_phase_duration('background_seal', 20.0)
                b.record_phase_duration('final_verification', 30.0)
                b.heartbeat(generation_active=False, seal_verify_active=False)
                metrics = b.snapshot_native(
                    [{'execution_seconds': 50.4, 'queue_seconds': 0.1}],
                    workers=1,
                    slots=1,
                )
                self.assertAlmostEqual(metrics['generation_wall_seconds'], 1.0)
                self.assertAlmostEqual(metrics['worker_seconds'], 1.0)
                self.assertAlmostEqual(metrics['worker_idle_ratio'], 0.0)
                self.assertAlmostEqual(metrics['sealing_and_verification_wall_seconds'], 50.0)
                self.assertAlmostEqual(metrics['background_seal_seconds'], 20.0)
                self.assertAlmostEqual(metrics['final_verification_seconds'], 30.0)
                self.assertAlmostEqual(metrics['worker_waiting_checker_seconds'], 0.4)
                self.assertAlmostEqual(metrics['native_checker_execution_seconds'], 50.4)
                self.assertAlmostEqual(metrics['native_checker_queue_seconds'], 0.1)
            finally:
                b.close()

        # 2. Reproduction of Issue 6B: overlapping concurrent native waits [10, 20] U [12, 18] == 10.0s,
        #    and request_seal does NOT inflate waiting_checker_seconds!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool = NativeCheckerPool(root / 'pool', max_llm_workers=1, native_slots=1)
            lib = ProofLibrary(root / 'lib.sqlite')
            mgmt = StubManagementHooks(lib)
            try:
                now = [0.0]
                pkg = {'theory': 'T', 'file_slot': 'Generated_01.thy', 'contracts': [
                    {'contract_id': 'c1', 'name': 'g1', 'exact_statement': 'lemma g1: "True"', 'contract_owned_context': []}
                ]}
                ws = TheoryWorkspace(root, 'T', pkg, checker_factory=_mock_checker_factory(_MockProofEvaluator()), pool=pool)
                mgmt.register_workspace(ws)
                sess = ws.acquire_lease('w1')
                har = TheoryAgentHarness(sess, library=lib, management=mgmt, max_tool_calls=2, clock=lambda: now[0])

                now[0] = 10.0
                cm1 = har.track_native_wait()
                cm1.__enter__()
                now[0] = 12.0
                cm2 = har.track_native_wait()
                cm2.__enter__()
                now[0] = 18.0
                cm2.__exit__(None, None, None)
                now[0] = 20.0
                cm1.__exit__(None, None, None)
                self.assertAlmostEqual(har.snapshot_waiting_checker_seconds(), 10.0)

                # Tool-call cap & non-native calls do not add to waiting_checker_seconds
                self.assertTrue(har.handle({'action': 'summary'})['ok'])
                r2 = har.handle({'action': 'summary'})
                self.assertTrue(r2['ok'])
                self.assertIn('dispatch_tool_calls_near_limit', r2.get('budget_warnings', ()))
                r3 = har.handle({'action': 'summary'})
                self.assertFalse(r3['ok'])
                self.assertIn('tool-call cap', r3['error'])
                self.assertTrue(har.handle({'action': 'yield_theory'})['ok'])
                self.assertAlmostEqual(har.snapshot_waiting_checker_seconds(), 10.0)
            finally:
                pool.close()

        # 3. Prompt, Codex isolation flags, and unified CLI help
        self.assertIn('edit_proofs', INSTRUCTION)
        self.assertIn('source_sha256', INSTRUCTION)
        self.assertIn('approval_policy="never"', clean_runtime_arguments({}, 'medium'))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            client = root / 'codex'
            client.write_text('#!/bin/sh\n')
            home = root / 'home'
            home.mkdir()
            cwd = root / 'cwd'
            cwd.mkdir()
            iso = ModelIsolation(base=root, client=client, cwd=cwd, home=home, image='sha256:' + 'a' * 64)
            try:
                joined = ' '.join(iso.command(['codex']))
                self.assertIn('dst=/codex-home', joined)
                self.assertIn('CODEX_HOME=/codex-home', joined)
            finally:
                iso.close()

        buf = io.StringIO()
        with self.assertRaises(SystemExit) as cm, redirect_stdout(buf):
            regen_main(['--help'])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn('--allow-legacy', self._capture_help(['export', '--help']))

    @staticmethod
    def _capture_help(argv):
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                regen_main(argv)
        except SystemExit:
            pass
        return buf.getvalue()
