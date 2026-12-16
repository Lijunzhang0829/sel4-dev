"""Probe a real workspace with controlled checker responses."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from regen.construction.workspace import NativeCheckerPool, ReservedByPendingCheckError, TheoryWorkspace
from regen.tests.construction import test_theory_construction as fixtures


class ProbeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        pool = NativeCheckerPool(root / 'pool', max_llm_workers=1, native_slots=1)
        self.addCleanup(pool.close)
        evaluator = fixtures._MockProofEvaluator()
        worker = patch('regen.checker.batch_checker.BatchWorker',
                       side_effect=lambda *args: fixtures._ControlledMockWorker(*args, evaluator))
        self.worker = worker.start()
        self.addCleanup(worker.stop)
        self.published = []
        package = fixtures.TheoryConstructionDeterministicTests._sample_package('Trial')
        self.ws = TheoryWorkspace(root, 'Trial', package, pool=pool,
                                  checker_factory=fixtures._mock_checker_factory(evaluator),
                                  experience_publisher=self.published.append)
        self.session = self.ws.acquire_lease('model')

    def edit(self, key, text):
        return self.session.edit_proof(key, text, base_sha256=self.session.read_summary()['source_sha256'])

    def test_closed_probe_is_disposable_and_uses_only_the_checked_prefix(self):
        self.edit('spec_A', 'by simp')
        first = self.session.submit_check(['spec_A'])
        self.edit('spec_B', 'by simp')
        with self.assertRaises(ReservedByPendingCheckError):
            self.session.check_probe(target_entry_id='spec_B')
        self.session.wait_check(first['task_id'])
        current = self.edit('spec_C', 'by simp')
        worker = self.ws.checker._batch_worker
        with patch.object(worker, 'check_sketch', wraps=worker.check_sketch) as check:
            probe = self.session.check_probe(target_entry_id='spec_C',
                                             source_sha256=current['source_sha256'], timeout_seconds=8)
            source, names = check.call_args.args
            self.assertEqual(names, [])
            self.assertEqual(check.call_args.kwargs['timeout'], 8)
            self.assertIn('lemma goal_a:', source)
            self.assertIn('lemma goal_c:', source)
            self.assertNotIn('lemma goal_b:', source)
            self.assertNotIn('sorry', source)
        self.assertEqual(probe['status'], 'probe_closed')
        self.assertFalse(probe['local_green_granted'])
        self.assertFalse(probe['publishable'])
        self.assertEqual(self.session.read_summary()['accepted_order'], ['spec_A'])
        self.assertEqual(len(self.published), 1)
        self.assertEqual(len(list((self.ws.root / 'probes').glob('*/probe-receipt.json'))), 1)
        real = self.session.submit_check(['spec_C'])
        self.assertEqual(self.session.wait_check(real['task_id'])['result']['new_green'], ['spec_C'])
        self.assertEqual(self.worker.call_count, 1)
        self.assertEqual(len(self.published), 2)

    def test_failed_probe_timeout_and_draft_validation(self):
        with self.assertRaisesRegex(ValueError, 'oops'):
            self.session.check_probe(target_entry_id='spec_B')
        stale = self.edit('spec_B', 'by simp')
        self.edit('spec_B', 'by FAIL_SKETCH')
        with self.assertRaises(ValueError):
            self.session.check_probe(target_entry_id='spec_B', source_sha256=stale['source_sha256'])
        for limit in (True, None, 0, 1.5, 31):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                self.session.check_probe(target_entry_id='spec_B', timeout_seconds=limit)
        self.assertEqual(self.worker.call_count, 0)
        probe = self.session.check_probe(target_entry_id='spec_B')
        self.assertEqual(probe['status'], 'probe_failed')
        self.assertIn('Sketch failed', probe['check']['diagnostic'])
        with patch.object(self.ws.checker._batch_worker, 'check_sketch',
                          return_value=dict(returncode=124, diagnostic='TIMEOUT')):
            timed_out = self.session.check_probe(target_entry_id='spec_B')
            self.assertEqual(timed_out['status'], 'probe_timeout')
        self.assertEqual(self.session.read_summary()['accepted_order'], [])
        self.assertEqual(self.ws.pending_native_checks_count(), 0)
        self.assertEqual(self.published, [])

    def test_probe_honors_fresh_process_protocol(self):
        from regen.checker.check_protocol import descriptor

        self.ws.checker.native_check_protocol = descriptor()
        self.edit('spec_A', 'by simp')
        with patch('regen.checker.total_sketch_check.check',
                   return_value=dict(returncode=124, diagnostic='total deadline')) as check:
            result = self.session.check_probe(target_entry_id='spec_A', timeout_seconds=6)
        self.assertEqual(check.call_args.args[3], [])
        self.assertEqual(check.call_args.kwargs['timeout'], 6)
        self.assertEqual(result['status'], 'probe_timeout')
        self.worker.assert_not_called()
        self.assertEqual(self.ws.pool.resources.active_memory_units, 0)
