import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from regen.__main__ import main as regen_main, select_specs
from regen.checker._runtime_io import digest
from regen.checker.isabelle_node_checker import IsabelleChecker
from regen.construction.agent_harness import StubManagementHooks, TheoryAgentHarness
from regen.construction.workspace import NativeCheckerPool, TheoryWorkspace
from regen.infrastructure.model_isolation import ModelIsolation
from regen.infrastructure.provider_runtime import clean_runtime_arguments, prepare_provider_home
from regen.library.engine import ProofLibrary
from regen.management.budget import Budget, utilization
from regen.management.campaign import Campaign
from regen.management.export import export_repository
from regen.management.model_worker import INSTRUCTION
from regen.management.pricing import planner_receipts, sol_estimate
from regen.tests.construction.test_theory_construction import _MockProofEvaluator, _mock_checker_factory
from regen.tests.management.fixtures import bundle


class PipelineTests(unittest.TestCase):
    def test_exact_scope_and_contract_id_disambiguation(self):
        rows = [{'name': name, 'contract_id': f'cid_{i}'} for i, name in enumerate(('foo', 'bar', 'bar'))]
        source = dict(contracts=rows, planning_input_id='full')
        scope = select_specs(source, ['foo'])
        self.assertEqual(scope['contracts'], rows[:1])
        self.assertNotEqual(scope['planning_input_id'], 'full')
        # Duplicate short name 'bar' fails by short name, but succeeds cleanly via unique contract_id!
        for names in (['bar'], ['foo', 'foo'], ['missing'], ['foo', 'cid_0']):
            with self.assertRaises(ValueError):
                select_specs(source, names)
        by_cid = select_specs(source, ['cid_2', 'foo'])
        self.assertEqual([c['contract_id'] for c in by_cid['contracts']], ['cid_0', 'cid_2'])

    def test_estimate_and_incomplete_planner_receipts_detection(self):
        usage = dict(input_tokens=140189, cached_input_tokens=116736, output_tokens=630)
        self.assertEqual(sol_estimate(usage)['estimated_usd'], 0.0648796)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'transcript').mkdir()
            (root / 'transcript/workspace-agent-000001.meta.json').write_text('{"state":"done"}')
            (root / 'transcript/workspace-agent-000001.ndjson').write_text(
                json.dumps(dict(type='turn.completed', usage=usage))
            )
            rec_ok = planner_receipts(root, 'gpt-6.2-sol')
            self.assertTrue(rec_ok['receipts_complete'])
            self.assertTrue(rec_ok['price']['receipts_complete'])
            self.assertEqual(rec_ok['price']['estimated_usd'], 0.0648796)

            # Second call timed out without emitting turn.completed -> receipts_complete MUST flip False!
            (root / 'transcript/workspace-agent-000002.meta.json').write_text('{"state":"timed_out"}')
            (root / 'transcript/workspace-agent-000002.ndjson').write_text('{"type":"turn.started"}\n')
            rec_incomplete = planner_receipts(root, 'gpt-6.2-sol')
            self.assertFalse(rec_incomplete['receipts_complete'])
            self.assertFalse(rec_incomplete['price']['receipts_complete'])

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

        # Verify atomic reservation under workers=4, max_dispatches=1 prevents double-dispatch race!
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

    def test_export_clean_complete_source_and_manifest(self):
        # 1. Verify complete_source omits REGEN_TIMING_* instrumentation by default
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
        self.assertIn('lemma spec_symm: "True"', clean_thy)
        diag_thy = renderer._complete_theory_source(graph, {'g1': 'by simp'}, theory_name='Complete_Generated_01', diagnostic_markers=True)
        self.assertIn('REGEN_TIMING_START g1', diag_thy)

        # 2. Verify export_repository writes clean .thy + export-manifest.json
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest = root / 'export'
            build = dict(session='Generated_Refine', theories=['Generated_01'], verdict='green',
                         root_content='root', root_sha256=hashlib.sha256(b'root').hexdigest(),
                         source_files={'Generated_01': clean_thy})
            seal = dict(
                build=build,
                theories={'Selected_Specs': 'theory-seal:abc'},
                theory_files={'Generated_01': {'theory': 'Selected_Specs', 'seal_id': 'theory-seal:abc'}},
                ownership={'g1': 'Selected_Specs'},
            )
            path = root / 'repository-seal.json'
            path.write_text(json.dumps(dict(seal, repository_seal=digest(seal))))
            export_repository(root, dest)
            self.assertEqual((dest / 'Generated_01.thy').read_text(), clean_thy)
            manifest = json.loads((dest / 'export-manifest.json').read_text())
            self.assertEqual(manifest['theory_files']['Generated_01']['theory'], 'Selected_Specs')
            self.assertEqual(manifest['ownership'], {'g1': 'Selected_Specs'})
            with self.assertRaises(FileExistsError):
                export_repository(root, dest)
            path.write_text(path.read_text().replace('spec_symm', 'changed'))
            with self.assertRaises(ValueError):
                export_repository(root, root / 'bad')

    def test_pre_turn_429_retry_and_400_zero_cost_closure_vs_mid_turn_crash(self):
        # 1. Pre-turn 429 on first attempt retries cleanly and succeeds on second attempt!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = bundle(root, {'A': ['a']})
            ev = _MockProofEvaluator()
            cmd_429_then_ok = ['python', '-c', """
import json, pathlib, subprocess
marker = pathlib.Path('/workspace/attempt.txt')
if not marker.exists():
    marker.write_text('1')
    print(json.dumps({'type': 'turn.started'}), flush=True)
    print(json.dumps({'type': 'error', 'message': 'Reconnecting... 1/5 (exceeded retry limit, last status: 429 Too Many Requests)'}), flush=True)
    raise SystemExit(1)
s = json.loads(subprocess.check_output(['python', '/tool.py', 'summary']))['data']
subprocess.check_output(['python', '/tool.py', 'read_entry', '--payload', json.dumps({'entry_id': s['open_ids'][0]})])
subprocess.check_output(['python', '/tool.py', 'yield_theory', '--payload', json.dumps({'summary': 'paused cleanly'})])
print(json.dumps({'type': 'turn.started'}), flush=True)
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 12, 'output_tokens': 3}}), flush=True)
"""]
            with Campaign(root / 'run429', plan, _mock_checker_factory(ev),
                          workers=1, rate_limit_retries=1, limits={'max_dispatches': 1}) as c:
                res = c.run(cmd_429_then_ok, timeout=30)
                self.assertEqual(res['status'], 'blocked', res)
                self.assertEqual(res['reasons'], {'A': 'max_dispatches'})
                self.assertEqual(c.budget.pending(), [])
                self.assertEqual(c.budget.tokens(), 15)

        # 2. Pre-turn 400 `turn.failed` closes with 0 tokens (`pending_usage == []`) and blocks cleanly
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = bundle(root, {'A': ['a']})
            ev = _MockProofEvaluator()
            cmd_400 = ['python', '-c', """
import json
print(json.dumps({'type': 'turn.started'}), flush=True)
print(json.dumps({'type': 'turn.failed', 'error': {'message': '{"status":400,"code":"model_not_found"}'}}), flush=True)
raise SystemExit(1)
"""]
            with Campaign(root / 'run400', plan, _mock_checker_factory(ev), workers=1) as c:
                res = c.run(cmd_400, timeout=30)
                self.assertEqual(res['status'], 'blocked')
                self.assertEqual(c.budget.pending(), [])
                self.assertIn('model_not_found', res['reasons']['A'])

        # 3. Mid-turn crash AFTER billable item (`agent_message`) MUST remain fail-closed (`pending_usage` non-empty)!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = bundle(root, {'A': ['a']})
            ev = _MockProofEvaluator()
            cmd_mid_crash = ['python', '-c', """
import json
print(json.dumps({'type': 'turn.started'}), flush=True)
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'working'}}), flush=True)
print(json.dumps({'type': 'turn.failed', 'error': {'message': '{"status":429}'}}), flush=True)
raise SystemExit(1)
"""]
            with Campaign(root / 'runcrash', plan, _mock_checker_factory(ev), workers=1) as c:
                res = c.run(cmd_mid_crash, timeout=30)
                self.assertEqual(res['status'], 'partial')
                self.assertEqual(len(res['pending_usage']), 1)

    def test_generation_vs_post_generation_idle_ratio_codex_isolation_and_tool_cap(self):
        # 1. Generation wall (60s) vs total wall (160s incl. 100s background seal/verify)
        ratios = utilization(
            160.0, 1, 1, 60.0,
            [{'execution_seconds': 96.0, 'queue_seconds': 0.0}],
            generation_wall=60.0,
            waiting_checker_seconds=18.5,
        )
        self.assertEqual(ratios['worker_idle_ratio'], 0.0)
        self.assertAlmostEqual(ratios['campaign_wall_worker_idle_ratio'], 0.625)
        self.assertEqual(ratios['post_generation_wall_seconds'], 100.0)
        self.assertEqual(ratios['worker_waiting_checker_seconds'], 18.5)

        # 2. Prompt & Codex runtime flags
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
                argv = iso.command(['codex'])
                joined = ' '.join(argv)
                self.assertIn('dst=/codex-home', joined)
                self.assertIn('CODEX_HOME=/codex-home', joined)
            finally:
                iso.close()

        # 3. Intra-turn tool-call cap allows yield_theory after hitting limit
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool = NativeCheckerPool(root / 'pool', max_llm_workers=1, native_slots=1)
            lib = ProofLibrary(root / 'lib.sqlite')
            mgmt = StubManagementHooks(lib)
            try:
                pkg = {'theory': 'T', 'file_slot': 'Generated_01.thy', 'contracts': [
                    {'contract_id': 'c1', 'name': 'g1', 'exact_statement': 'lemma g1: "True"', 'contract_owned_context': []}
                ]}
                ws = TheoryWorkspace(root, 'T', pkg, checker_factory=_mock_checker_factory(_MockProofEvaluator()), pool=pool)
                mgmt.register_workspace(ws)
                sess = ws.acquire_lease('w1')
                har = TheoryAgentHarness(sess, library=lib, management=mgmt, max_tool_calls=2)
                self.assertTrue(har.handle({'action': 'summary'})['ok'])
                r2 = har.handle({'action': 'summary'})
                self.assertTrue(r2['ok'])
                self.assertIn('dispatch_tool_calls_near_limit', r2.get('budget_warnings', ()))
                r3 = har.handle({'action': 'summary'})
                self.assertFalse(r3['ok'])
                self.assertIn('tool-call cap', r3['error'])
                # yield_theory must still be permitted even when cap is reached!
                self.assertTrue(har.handle({'action': 'yield_theory'})['ok'])
            finally:
                pool.close()

        # 4. Unified CLI `--help` renders subcommand descriptions cleanly
        buf = io.StringIO()
        from contextlib import redirect_stdout
        with self.assertRaises(SystemExit) as cm, redirect_stdout(buf):
            regen_main(['--help'])
        self.assertEqual(cm.exception.code, 0)
        help_text = buf.getvalue()
        self.assertIn('python3 -m regen', help_text)
        self.assertIn('plan', help_text)
        self.assertIn('export', help_text)
