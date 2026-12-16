"""Lease transfer, lost replies, durable import decisions and scheduling hints."""
from contextlib import contextmanager
import errno
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from regen.checker._runtime_io import digest
from regen.management.campaign import Campaign
from regen.management.model_worker import ModelWorker
from regen.tests.construction.test_theory_construction import (
    LIVE_DATASET_ROOT, _live_semantic_base_checker_factory, _mock_checker_factory, _MockProofEvaluator,
)
from regen.tests.management.fixtures import bundle, call, prove, seal


class ImportJobs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.plan = bundle(self.root, {'A': ['a'], 'B': ['b'], 'C': ['c']})
        self.factory = _mock_checker_factory(_MockProofEvaluator())
        self.params = dict(provider_theory='B', seal_id='cert', expected_context_revision=0,
                           background=True, request_id='request-1')
        self.source = 'theory Generated_02 imports Main begin end'
        self.binding = dict(theory='B', checkpoint='Generated_02', direct=True,
                            source_hash=digest(self.source), seal_id='cert', commit_id='head')
        self.entered = threading.Event()
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def campaign(self, **kwargs):
        return Campaign(self.root/'run', self.plan, self.factory, workers=1, **kwargs)

    def build(self, checker, theories):
        self.entered.set()
        if not self.release.wait(5):
            raise TimeoutError('test gate')
        (checker.generated_dir.parent / 'heaps').mkdir()
        return dict(verdict='green')

    def install_provider(self, campaign):
        campaign.seals['B'] = dict(seal_id='cert', seal_evidence={'source_text': self.source})
        for stub in (patch('regen.management.imports.closure', return_value=[self.binding]),
                     patch('regen.checker.isabelle_node_checker.IsabelleChecker.check_declarations',
                           return_value=dict(verdict='green')),
                     patch('regen.checker.isabelle_node_checker.IsabelleChecker.build_generated_session',
                           autospec=True, side_effect=self.build)):
            stub.start()
            self.addCleanup(stub.stop)

    def test_background_job_releases_model_and_replays_lost_reply(self):
        with self.campaign() as campaign:
            self.install_provider(campaign)
            a = campaign.dispatch('A')
            job = call(a, 'request_import', **self.params)
            try:
                self.assertTrue(self.entered.wait(3))
                campaign.finish(a)
                self.assertFalse(campaign.scheduler.running)
                other = campaign.dispatch('C')
                self.assertFalse(a.handle(dict(action='edit_proof', params=dict(
                    entry_id='a', proof_body='by simp', base_sha256=a.workspace.current_draft_sha256())))['ok'])
                self.assertEqual(call(a, 'import_status', request_id='request-1')['stage'], 'building')
                self.assertEqual(call(a, 'request_import', **self.params)['job_id'], job['job_id'])
                with self.assertRaisesRegex(AssertionError, 'Conflicting request_id'):
                    call(a, 'request_import', **dict(self.params, reason='changed'))
                campaign.finish(other)
                with self.assertRaisesRegex(RuntimeError, 'not eligible'):
                    campaign.dispatch('A')
            finally:
                self.release.set()
            result = campaign.jobs[('import', job['job_id'])].result(timeout=5)
            self.assertEqual(result['status'], 'imported', result)
            again = campaign.dispatch('A')
            self.assertEqual(call(again, 'summary')['last_import']['job_id'], job['job_id'])
            self.assertEqual(call(again, 'request_import', **self.params)['context_revision'], 1)
            self.assertEqual(len([e for e in campaign.journal.events if e['kind'] == 'decision']), 1)
            self.assertFalse(campaign.budget.pending())
            campaign.finish(again)

    def test_failure_preserves_head_and_reopens_consumer(self):
        with self.campaign() as campaign:
            self.install_provider(campaign)
            self.release.set()
            a = campaign.dispatch('A')
            before = a.workspace.journal.replay_snapshot()['commit_id']
            with patch('regen.management.imports.reverify', side_effect=ValueError('changed proposition')):
                job = call(a, 'request_import', **self.params)
                campaign.finish(a)
                result = campaign.jobs[('import', job['job_id'])].result(timeout=5)
            self.assertEqual(result['status'], 'import_failed')
            self.assertEqual(a.workspace.journal.replay_snapshot()['commit_id'], before)
            self.assertFalse((a.workspace.root / 'contexts/1').exists())
            self.assertFalse(campaign.stopping.is_set())
            h = campaign.dispatch('A')
            self.assertEqual(call(h, 'summary')['context_revision'], 0)
            campaign.finish(h)
        with self.campaign(resume=True) as campaign:
            h = campaign.dispatch('A')
            self.assertEqual(call(h, 'import_status', request_id='request-1')['error'], 'changed proposition')
            campaign.finish(h)

    def test_restart_before_execution_does_not_dispatch_stale_worker(self):
        with self.campaign() as campaign:
            self.install_provider(campaign)
            a = campaign.dispatch('A')
            with patch('regen.management.import_jobs.start'):
                job = call(a, 'request_import', **self.params)
                campaign.finish(a)
        # The test provider is synthetic and is not present on reopen.
        with patch('regen.management.imports.closure', side_effect=ValueError('missing provider')):
            with self.campaign(resume=True) as campaign:
                result = campaign.jobs[('import', job['job_id'])].result(timeout=5)
                self.assertEqual(result['status'], 'import_failed')
                a = campaign.dispatch('A')
                self.assertEqual(call(a, 'summary')['context_revision'], 0)
                campaign.finish(a)

    def test_disk_full_during_handoff_does_not_start_job(self):
        with self.campaign() as campaign:
            self.install_provider(campaign)
            a = campaign.dispatch('A')
            with patch.object(a.workspace, '_save_meta', side_effect=OSError(errno.ENOSPC, 'injected')):
                self.assertFalse(a.handle(dict(action='request_import', params=self.params))['ok'])
            self.assertTrue(campaign.stopping.is_set())
            self.assertFalse(campaign.jobs)
            self.assertEqual(a.workspace.meta['active_worker_id'], a.session.worker_id)
            campaign.finish(a)

    def test_rejected_background_submission_keeps_durable_request(self):
        with self.campaign() as campaign:
            self.install_provider(campaign)
            a = campaign.dispatch('A')
            with patch.object(campaign.background, 'submit', side_effect=RuntimeError('no threads')):
                with self.assertRaisesRegex(AssertionError, 'no threads'):
                    call(a, 'request_import', **self.params)
            self.assertEqual(campaign.pause_reason, 'import_submission_failed')
            self.assertEqual(json.loads(a.workspace.meta_path.read_text())['pending_import']['request_id'],
                             'request-1')
            campaign.finish(a)

    def test_pause_after_build_preserves_job_and_exhausted_resume_defers_it(self):
        with self.campaign(limits={'tokens': 5}) as campaign:
            self.install_provider(campaign)
            a = campaign.dispatch('A')
            job = call(a, 'request_import', **self.params)
            try:
                self.assertTrue(self.entered.wait(3))
                campaign.finish(a)
                campaign.budget.begin('paid', 'A')
                campaign.budget.finish('paid', dict(input_tokens=5))
            finally:
                self.release.set()
            result = campaign.jobs[('import', job['job_id'])].result(timeout=5)
            self.assertEqual(result['status'], 'paused')
            self.assertEqual(a.workspace.meta['schedule_state'], 'importing')
        with patch('regen.management.import_jobs.start') as start:
            with self.campaign(resume=True, limits={'tokens': 5}) as campaign:
                self.assertEqual(campaign.pause_reason, 'budget_exhausted')
                start.assert_not_called()

    def test_model_disconnect_after_handoff_keeps_unknown_tail_and_other_theories_running(self):
        self._exit_after_handoff('{"type":"turn.failed","error":{"message":"network disconnected"}}')

    def test_abrupt_exit_after_handoff(self):
        self._exit_after_handoff('')

    def test_abrupt_exit_after_handoff_strict_budget(self):
        self._exit_after_handoff('', strict=True)

    def test_abrupt_exit_after_handoff_with_final_receipt(self):
        self._exit_after_handoff('{"type":"turn.completed","usage":{"input_tokens":17}}',
                                 strict=True, confirmed=True)

    def _exit_after_handoff(self, terminal, *, strict=False, confirmed=False):
        @contextmanager
        def launch(model, inputs, notes, api, dispatch):
            script = """
import json, socket, sys
print('{"type":"turn.started"}')
with socket.socket(socket.AF_UNIX) as client:
    client.connect(sys.argv[1])
    client.sendall(sys.argv[2].encode() + bytes([10]))
    assert json.loads(client.makefile().readline())['ok']
print(sys.argv[3])
raise SystemExit(1)
"""
            payload = json.dumps(dict(action='request_import', params=self.params))
            yield [sys.executable, '-c', script, str(api/'theory.sock'), payload, terminal], None

        limits = {'wall_seconds': 300}
        if strict:
            limits['tokens'] = 1000
        with self.campaign(limits=limits) as campaign:
            self.install_provider(campaign)
            a = campaign.dispatch('A', reserve_budget=True)
            try:
                with patch.object(ModelWorker, 'launch', launch), patch('regen.management.workers.subprocess.run'):
                    campaign._work(a, ModelWorker('offline', {}), '', 5)
                if strict and not confirmed:
                    self.assertTrue(campaign.stopping.is_set())
                    self.assertEqual(campaign.budget.pending()[0]['id'], a.session.worker_id)
                    self.assertFalse(campaign.budget.unknown_usage())
                    return
                self.assertFalse(campaign.stopping.is_set())
                if confirmed:
                    self.assertEqual(campaign.budget.tokens(), 17)
                    self.assertFalse(campaign.budget.unknown_usage())
                else:
                    self.assertEqual(campaign.budget.unknown_usage()[0]['id'], a.session.worker_id)
                self.assertFalse(campaign.budget.pending())
                self.assertFalse(campaign.scheduler.deferred_until)
                campaign.finish(campaign.dispatch('C'))
            finally:
                self.release.set()
            result = next(iter(campaign.jobs.values())).result(timeout=5)
            self.assertEqual(result['status'], 'imported')

    def test_wait_survives_restart_and_prefers_requested_provider(self):
        with self.campaign() as campaign:
            a = campaign.dispatch('A')
            call(a, 'yield_theory', waiting_for_theories=['C', 'C'], wait_mode='any')
            campaign.finish(a)
        with self.campaign(resume=True) as campaign:
            self.assertEqual(next(campaign.scheduler.candidates()), 'C')
            campaign.scheduler.blocked['C'] = 'cooldown'
            self.assertEqual(next(campaign.scheduler.candidates()), 'B')
            # The scheduler can always choose a waiting consumer when it is the only work.
            campaign.scheduler.blocked['B'] = 'blocked'
            a = campaign.dispatch()
            self.assertEqual(call(a, 'summary')['prior_waiting']['waiting_for_theories'], ['C'])
            campaign.finish(a)

    def test_fifo_ablation_keeps_original_ordering(self):
        with self.campaign(scheduling='fifo') as campaign:
            a = campaign.dispatch()
            call(a, 'yield_theory', waiting_for_theories=['C'])
            campaign.finish(a)
            self.assertEqual(list(campaign.scheduler.candidates()), ['B', 'C', 'A'])

    def test_library_demand_grants_one_rotation_before_oldest_work(self):
        with self.campaign() as campaign:
            a = campaign.dispatch('A')
            candidate = campaign.library.register_generalization_candidate(
                theory_id='C', helper_id='shared', helper_name='shared', statement='lemma shared: "True"')
            call(a, 'yield_theory', waiting_for_artifacts=[candidate['artifact_id']])
            campaign.finish(a)
            for _ in range(2):
                provider = campaign.dispatch()
                self.assertEqual(provider.workspace.theory_id, 'C')
                self.assertEqual(call(provider, 'summary')['waiting_consumers'], ['A'])
                campaign.finish(provider)
            self.assertEqual(next(campaign.scheduler.candidates()), 'B')

    def test_live_export_priority_respects_wait_mode(self):
        with self.campaign() as campaign:
            a = campaign.dispatch('A')
            call(a, 'yield_theory', waiting_for_artifacts=['artifact'], waiting_for_theories=['B'],
                 wait_mode='any')
            campaign.finish(a)
            with patch.object(campaign.scheduler, '_artifact_providers', return_value={'artifact': ('C', None)}):
                provider = campaign.dispatch('C')
                self.assertEqual(call(provider, 'summary')['waiting_consumers'], ['A'])
                campaign.finish(provider)
            campaign.workspaces['C'].meta.update(sealed=True, schedule_state='sealed')
            with patch.object(campaign.scheduler, '_artifact_providers', return_value={'artifact': ('C', 'seal')}):
                self.assertEqual(next(campaign.scheduler.candidates()), 'A')
                a = campaign.dispatch()
                call(a, 'yield_theory', waiting_for_artifacts=['artifact'], waiting_for_theories=['B'],
                     wait_mode='all')
                campaign.finish(a)
                self.assertEqual(next(campaign.scheduler.candidates()), 'B')
                self.assertTrue(any(e.get('wait_satisfied') for e in campaign.journal.events))

    def test_committed_import_recovers_after_interrupted_ack_without_rebuilding(self):
        with self.campaign() as campaign:
            self.install_provider(campaign)
            self.release.set()
            a = campaign.dispatch('A')
            with patch.object(a.workspace, 'yield_theory', side_effect=InterruptedError('after commit')):
                job = call(a, 'request_import', **self.params)
                campaign.finish(a)
                with self.assertRaisesRegex(InterruptedError, 'after commit'):
                    campaign.jobs[('import', job['job_id'])].result(timeout=5)
            self.assertEqual(a.workspace.meta['pending_import']['result']['stage'], 'committed')
            a.workspace._save_meta()  # Simulate a late accounting write from the previous worker.
        with patch('regen.management.campaign.closure',
                   side_effect=lambda seals, direct, consumer: [self.binding] if direct else []):
            with self.campaign(resume=True) as campaign:
                result = campaign.jobs[('import', job['job_id'])].result(timeout=5)
                self.assertEqual(result['status'], 'imported')
                self.assertEqual(result['context_revision'], 1)
                self.assertEqual(len([e for e in campaign.journal.events if e['kind'] == 'decision']), 1)


@unittest.skipUnless((LIVE_DATASET_ROOT / 'checker-context.json').exists(), 'requires Semantic_Base')
class LiveImport(unittest.TestCase):
    def test_certified_import_rechecks_prefix_and_preserves_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = bundle(root, {'Provider': ['shared_fact'], 'Consumer': ['before_import', 'after_import']})
            with Campaign(root/'run', plan, _live_semantic_base_checker_factory(),
                          workers=1, slots=2, limits={'native_memory_units': 4}) as campaign:
                provider = campaign.dispatch('Provider')
                prove(provider, 'shared_fact')
                record = seal(campaign, provider)
                consumer = campaign.dispatch('Consumer')
                prove(consumer, 'before_import')
                call(consumer, 'edit_proof', entry_id='after_import', proof_body='by (rule shared_fact)',
                     base_sha256=consumer.workspace.current_draft_sha256())
                job = call(consumer, 'request_import', background=True, request_id='first',
                           provider_theory='Provider', expected_context_revision=0, seal_id=record['seal_id'])
                campaign.finish(consumer)
                result = campaign.jobs[('import', job['job_id'])].result(timeout=600)
                self.assertEqual(result['status'], 'imported', result)
                consumer = campaign.dispatch('Consumer')
                self.assertEqual(call(consumer, 'summary')['accepted_order'], ['before_import'])
                task = call(consumer, 'submit_check', entry_ids=['after_import'])
                self.assertEqual(call(consumer, 'wait_check', task_id=task['task_id'])['new_green'], ['after_import'])
                call(consumer, 'yield_theory')
                campaign.finish(consumer)
