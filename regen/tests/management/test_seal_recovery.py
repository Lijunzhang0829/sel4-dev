"""Exercise the real seal renderer, evidence binding and journal without launching Docker."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from regen.checker.check_executor import _native_run
from regen.checker.check_protocol import descriptor
from regen.checker.isabelle_node_checker import IsabelleChecker
from regen.checker.seal_progress import AuditProgress
from regen.management.publication import publish, SealStages
from regen.management.transactions import Journal


class SealRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        self.checker = IsabelleChecker(
            root, root / 'work', heaps_dir=root / 'heaps', l4v_dir=root / 'l4v',
            semantic_workspace=root / 'semantic', isabelle_dir=root / 'isabelle')
        node = dict(id='a', name='a', statement='lemma a: "True"')
        graph = dict(theory='A', file_slot='Generated_01.thy', revision=1,
                     nodes=[node], execution_order=['a'])
        state = dict(graph=graph, proofs={'a': 'by simp'}, accepted_order=['a'],
                     context_imports=self.checker.imports(), context_provider_bindings=[])
        self.snap = dict(state=state, commit_id='head')
        self.ws = SimpleNamespace(
            root=root, checker=self.checker, heaps_dir=self.checker.heaps_dir,
            theory_id='A', _lock=threading.RLock(),
            package=dict(contracts=[dict(contract_id='a')]), pool=SimpleNamespace(resources=None),
            pending_native_checks_count=lambda: 0, seal_and_archive=Mock(),
            journal=SimpleNamespace(replay=lambda: state, replay_snapshot=lambda: self.snap,
                                    _verified=self.snap),
            meta=dict(seal_tx='tx', schedule_state='sealing', seal_head='head',
                      accepted_revisions={'a': 'rev'}))
        self.campaign = SimpleNamespace(
            journal=Journal(root, 'run'), identity={'environment': 'original'}, seals={},
            budget=SimpleNamespace(exhausted=lambda: False), seal_retries=1, log_mode='debug',
            pausing=False, stopping=SimpleNamespace(wait=lambda seconds: False, is_set=lambda: False),
            deliver_library=Mock())

    def test_idle_progress_hard_cap_and_partial_diagnostic(self):
        watch = AuditProgress(self.root, {'a': 'a.tsv', 'b': 'b.tsv'}, 900)
        (self.root / 'a.tsv').touch()
        self.assertEqual(watch.deadline(672), 900)
        (self.root / 'a.tsv').write_text('receipt')
        self.assertEqual(watch.deadline(893), 1793)
        self.assertEqual(watch.deadline(1200), 1793)
        (self.root / 'b.tsv').write_text('receipt')
        self.assertEqual(watch.deadline(1400), 1800)
        self.assertEqual(watch.deadline(1801), 1800)

        process = Mock()
        process.communicate.side_effect = [
            subprocess.TimeoutExpired([], .2, output=b'last marker'), ('', '')]
        process.poll.return_value = None
        with patch('subprocess.Popen', return_value=process), \
             patch('regen.checker.check_executor.time.monotonic', side_effect=[0, 0, 901]):
            with self.assertRaises(subprocess.TimeoutExpired) as raised:
                _native_run([], timeout=1800, progress_deadline=lambda elapsed: 900)
        self.assertEqual(raised.exception.timeout, 900)
        self.assertEqual(raised.exception.stdout, b'last marker')
        process.kill.assert_called_once()

    def test_recover_only_matching_successful_stages(self):
        initial = SealStages(self.campaign, self.ws, self.snap)
        operation = Mock(return_value=dict(verdict='green', returncode=0))
        initial.run('complete', operation)
        self.campaign.journal = Journal(self.root, 'run')
        restored = SealStages(self.campaign, self.ws, self.snap)
        restored.run('complete', operation)
        operation.assert_called_once()
        self.campaign.identity['environment'] = 'different'
        SealStages(self.campaign, self.ws, self.snap).run('complete', operation)
        self.assertEqual(operation.call_count, 2)
        self.snap['commit_id'] = 'different-head'
        SealStages(self.campaign, self.ws, self.snap).run('complete', operation)
        self.assertEqual(operation.call_count, 3)

    def test_missing_audit_tsv_forces_fresh_audit(self):
        path = self.root / 'a.tsv'
        def audit(*, monitor_progress):
            path.write_text('tsv')
            return dict(verdict='green', returncode=0, complete_theory_audit={
                'proof_dependency_paths': {'a': {'raw': str(path)}}})
        operation = Mock(side_effect=audit)
        stages = SealStages(self.campaign, self.ws, self.snap)
        stages.run('audit', operation)
        stages.run('audit', operation)
        operation.assert_called_once_with(monitor_progress=True)
        path.unlink()
        stages.run('audit', operation)
        self.assertEqual(operation.call_count, 2)

    def test_pause_after_complete_preserves_stage_for_resume(self):
        def pause_during_complete(command, **kwargs):
            self.campaign.pausing = True
            return subprocess.CompletedProcess(command, 0, 'ok', '')

        with patch('regen.checker.isabelle_node_checker.native_run', side_effect=pause_during_complete) as run:
            result = publish(self.campaign, self.ws)
        self.assertEqual(result, dict(status='partial', reason='seal_paused'))
        run.assert_called_once()
        self.assertEqual(self.ws.meta['schedule_state'], 'sealing')
        self.assertFalse(self.campaign.seals)
        self.campaign.pausing = False
        self.campaign.journal = Journal(self.root, 'run')
        stages = SealStages(self.campaign, self.ws, self.snap)
        complete = Mock()
        self.assertEqual(stages.run('complete', complete)['verdict'], 'green')
        complete.assert_not_called()

    def test_timeout_retries_only_audit_then_publishes_once(self):
        calls = []
        def native(command, **kwargs):
            if 'progress_deadline' in kwargs:
                calls.append('audit')
                if calls.count('audit') == 1:
                    return subprocess.CompletedProcess(command, 124, '', 'deadline')
                out = self.checker.work_dir / 'complete-theory-audit'
                (out / 'automation-context.tsv').touch()
                (out / 'proof-dependencies-a-ca978112ca.tsv').write_text(
                    'EXPORTED_THM\t61\t30\nHAS_SKIP_PROOF\t66616c7365\nORACLE_COUNT\t30\n')
            else:
                calls.append(command[-1] if 'build' in command else 'complete')
            return subprocess.CompletedProcess(command, 0, 'ok', '')

        with patch('regen.checker.isabelle_node_checker.native_run', side_effect=native):
            record = publish(self.campaign, self.ws)
            self.assertEqual(record, publish(self.campaign, self.ws))
        self.assertEqual(calls, ['complete', 'audit', 'audit', 'Sealed_Refine', 'Generated_Refine'])
        kinds = [e['kind'] for e in self.campaign.journal.events]
        self.assertEqual(kinds.count('seal_stage_reused'), 1)
        self.assertEqual(kinds.count('published'), 1)
        self.ws.seal_and_archive.assert_called_once()

    def test_fixed_total_protocol_does_not_extend(self):
        self.checker.native_check_protocol = descriptor()
        state = self.snap['state']
        response = subprocess.CompletedProcess([], 124, '', 'deadline')
        with patch('regen.checker.isabelle_node_checker.native_run', return_value=response) as run:
            result = self.checker.audit_complete_theory(state['graph'], state['proofs'], monitor_progress=True)
        self.assertNotIn('progress_deadline', run.call_args.kwargs)
        self.assertLessEqual(run.call_args.kwargs['timeout'], 300)
        self.assertEqual(result['timeout_scope'], 'total-check')
