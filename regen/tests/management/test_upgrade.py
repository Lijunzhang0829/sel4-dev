"""Interrupted wall-clock runs may cross one explicitly pinned repair boundary."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from regen.checker._runtime_io import digest
from regen.management.campaign import Campaign
from regen.management.reporting import status
from regen.tests.construction.test_theory_construction import _mock_checker_factory, _MockProofEvaluator
from regen.tests.management.fixtures import bundle


def version(tag, path='management/workers.py'):
    files = {path: tag}
    return dict(files=files, git_head=tag, source_sha256=digest(files))


class RecoveryUpgrade(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / 'run'
        self.plan = bundle(base, {'A':['a']})
        self.factory = _mock_checker_factory(_MockProofEvaluator())
        self.code = self.enterContext(patch('regen.management.campaign.code_fingerprint'))
        self.code.return_value = version('old')
        self.enterContext(patch('regen.management.upgrade.subprocess.check_output', return_value=''))
        self.enterContext(patch('regen.management.upgrade.os.kill', side_effect=ProcessLookupError))
        self.limits = {'wall_seconds': 800}
        self.approval = (version('old')['source_sha256'], version('new')['source_sha256'], ['lost'])

    def campaign(self, **kw):
        return Campaign(self.root, self.plan, self.factory, limits=self.limits, **kw)

    def interrupt(self):
        with self.campaign() as c:
            b = c.budget
            b.open_segment()
            b.begin('ok','A')
            b.finish('ok', dict(input_tokens=10,output_tokens=2))
            b.begin('lost','A')
            b.heartbeat('lost', 123456)
            path = self.root / 'theories/A/calls/lost/events.jsonl'
            path.parent.mkdir(parents=True)
            path.write_text('{"type":"turn.started"}\n')
            c.dispatch()
        self.code.return_value = version('new')

    def test_frozen_identity_missing_receipt_and_second_resume(self):
        self.interrupt()
        original = (self.root/'campaign.json').read_bytes()
        with self.assertRaises(ValueError):
            self.campaign(resume=True)
        with self.assertRaises(ValueError):
            self.campaign(resume=True, upgrade=self.approval, slots=2)
        with self.assertRaises(ValueError):
            self.campaign(resume=True, upgrade=(*self.approval[:2], []))
        with self.campaign(resume=True, upgrade=self.approval) as c:
            self.assertEqual(c.budget.pending(), [])
            self.assertEqual(c.budget.tokens(), 12)
            self.assertEqual(status(self.root)['unknown_usage'], 1)
            self.assertFalse(c.report()['receipts_complete'])
            self.assertEqual(c.workspaces['A'].meta['schedule_state'], 'suspended')
            self.assertGreater(c.budget.offset, 0)
            with self.assertRaises(ValueError):
                c.budget.heartbeat('lost', pid=123456)
        self.assertEqual(original, (self.root/'campaign.json').read_bytes())
        marker = self.root/'upgrades/upgrade-0001.json'
        marker.unlink()  # simulate committed decision before JSON publication
        with self.campaign(resume=True, until_ms=1) as c:
            self.assertTrue(marker.is_file())
            self.assertEqual(c.budget.tokens(), 12)
            c._check_window()
            self.assertTrue(c.pausing)
            self.assertEqual(c.cutoff, 1)
            c.budget.close_tail('lost', dict(input_tokens=4), 'provider receipt')
            self.assertEqual(c.budget.tokens(), 16)
            self.assertFalse(c.budget.unknown_usage())
        self.code.return_value = version('other')
        with self.assertRaises(ValueError):
            self.campaign(resume=True)

    def test_no_unapproved_semantic_changes(self):
        self.interrupt()
        self.code.return_value = version('new','checker/batch_checker.ML')
        with self.assertRaisesRegex(ValueError, 'outside allowed'):
            self.campaign(resume=True, upgrade=self.approval)

    def test_token_limits_keep_strict_accounting(self):
        self.limits['tokens'] = 1000
        self.interrupt()
        with self.assertRaisesRegex(ValueError,'wall-only'):
            self.campaign(resume=True, upgrade=self.approval)

    def test_watchdog_second_upgrade(self):
        self.interrupt()
        with self.campaign(resume=True, upgrade=self.approval):
            pass
        self.code.return_value = version('watch')
        approval = (version('new')['source_sha256'], version('watch')['source_sha256'], [])
        with self.assertRaises(ValueError):
            self.campaign(resume=True, upgrade=self.approval)
        with self.campaign(resume=True, upgrade=approval):
            pass
        with self.campaign(resume=True) as c:
            self.assertEqual(c.budget.tokens(), 12)
        with self.assertRaises(ValueError):
            self.campaign(resume=True, workers=7)

    def test_watchdog_stall_releases_lease_preserves_receipts(self):
        from regen.management.workers import WorkerStalled
        with self.campaign() as c:
            h = c.dispatch(reserve_budget=True)
            key = h.session.worker_id
            c.budget.mark_launching(key)
            c.budget.heartbeat(key, 123456, observed_usage=dict(input_tokens=7),
                               turn=(1, dict(input_tokens=7)))
            with patch('regen.management.campaign.run_worker', side_effect=WorkerStalled(key)):
                c._work(h, None, '', 100)
            self.assertFalse(c.stopping.is_set())
            self.assertFalse(c.budget.pending())
            self.assertEqual(c.budget.unknown_usage()[0]['id'], key)
            self.assertEqual(c.budget.tokens(), 7)
            self.assertIsNone(c.dispatch())
            self.assertIsNone(h.workspace.meta['active_worker_id'])
            c.scheduler.time_fn = lambda: 10**12
            new = c.dispatch()
            self.assertGreater(new.session.lease_epoch, h.session.lease_epoch)
            c.finish(new)

    def test_stall_limits(self):
        self.limits['tokens'] = 100
        with self.campaign() as c:
            c.budget.begin('stalled','A')
            c.budget.heartbeat('stalled', 123)
            self.assertFalse(c.budget.interrupt_stalled('stalled'))
            self.assertTrue(c.budget.pending())
            c.budget.finish('stalled', dict(input_tokens=1))
            c._defer_stall('A','a')
            c._defer_stall('B','b')
            self.assertGreater(c._cooldown_until, c.scheduler.time_fn())
            for i in range(3):
                c._defer_stall('A',str(i))
            self.assertIn('A', c.scheduler.blocked)

    def test_failed_commands_cannot_keep_worker_alive(self):
        from io import BytesIO
        from regen.management.workers import ProgressWatch, UsageStream
        stream = UsageStream()
        watch = ProgressWatch(0)
        events = []
        for now in range(0, 1801, 30):
            item = dict(type='command_execution', status='failed', exit_code=1,
                        id=str(now), aggregated_output='reservation denied')
            for kind in ('item.started', 'item.completed'):
                stream.drain(BytesIO(json.dumps(dict(type=kind, item=item)).encode()), eof=True)
            event = watch.poll(now, stream.progress, False)
            if event:
                events.append((now, event))
        self.assertEqual(events, [(300, 'suspected_stall'), (600, 'idle_diagnosis'), (900, 'stalled')])
        self.assertEqual(stream.activity, 122)
        self.assertEqual(stream.failed_commands, 61)
        self.assertEqual(stream.repeated_failures, 60)
        self.assertTrue(stream.turn_billable_activity)

    def test_only_new_edits_and_native_results_refresh_watch(self):
        from regen.management.workers import ProgressWatch, UsageStream
        from regen.tests.management.fixtures import call
        from regen.construction.workspace import ReservedByPendingCheckError
        with self.campaign() as c:
            h = c.dispatch()
            stream = UsageStream(work_progress=h.work_progress)
            watch = ProgressWatch(0)
            params = dict(entry_id='a', proof_body='by simp', request_id='edit',
                          base_sha256=h.workspace.current_draft_sha256())
            call(h, 'edit_proof', **params)
            self.assertEqual(stream.progress, 1)
            watch.poll(100, stream.progress, False)
            call(h, 'edit_proof', **params)
            for _ in range(2):
                call(h, 'summary')
                with patch.object(h.session, 'edit_proof', side_effect=ReservedByPendingCheckError('busy')):
                    reply = h.handle(dict(action='edit_proof', params=dict(entry_id='a', proof_body='by simp',
                                          base_sha256=h.workspace.current_draft_sha256())))
                    self.assertEqual(reply['error_type'], 'ReservedByPendingCheckError')
            self.assertEqual(watch.poll(400, stream.progress, h.worker_busy()), 'suspected_stall')
            result = dict(status='probe_failed', target_entry_id='a', wall_ms=10,
                          source_sha256=h.workspace.current_draft_sha256(),
                          check=dict(diagnostic='goal A'))
            with patch.object(h.session, 'check_probe', return_value=result):
                for now, diag, expected in [(401, 'goal A', 2), (600, 'goal A', 2),
                                            (700, 'goal B', 3), (800, 'goal A', 3)]:
                    result.update(wall_ms=now, check=dict(diagnostic=diag))
                    call(h, 'check_probe', target_entry_id='a')
                    self.assertEqual(stream.progress, expected)
                    watch.poll(now, stream.progress, h.worker_busy())
            self.assertEqual(watch.last, 700)
            c.finish(h)

    def test_progress_watch(self):
        from regen.management.workers import ProgressWatch, UsageStream
        from io import BytesIO
        stream = UsageStream()
        watch = ProgressWatch(0)
        for now, expected in [(300,'suspected_stall'),(600,'idle_diagnosis'),(900,'stalled')]:
            stream.drain(BytesIO(b'{"type":"error","message":"Reconnecting..."}\n'), eof=False)
            self.assertTrue(stream.transport_failure)
            self.assertEqual(watch.poll(now, stream.progress, False), expected)
        stream.drain(BytesIO(b'{"type":"item.completed","item":{"type":"command_execution"}}\n'), eof=False)
        self.assertFalse(stream.transport_failure)
        self.assertEqual(stream.progress, 0)
        self.assertEqual(stream.activity, 1)
        self.assertIsNone(watch.poll(901, stream.progress, False))
        self.assertEqual(watch.last, 0)
        self.assertIsNone(watch.poll(2500, stream.progress, True))
        self.assertIsNone(watch.poll(2510, stream.progress, False))
        stream.drain(BytesIO(b'{"type":"turn.failed","error":{"message":"error sending request"}}\n'), eof=True)
        self.assertTrue(stream.transport_failure)

    def test_uncollected_native_result_does_not_hide_stall(self):
        with self.campaign() as c:
            h = c.dispatch()
            w = h.workspace
            w._in_flight['test'] = {}
            w.pool.executor.records['test'] = dict(status='running')
            self.assertTrue(h.worker_busy())
            w.pool.executor.records['test']['status'] = 'completed'
            self.assertFalse(h.worker_busy())
            self.assertEqual(w.pending_native_checks_count(), 1)
            del w._in_flight['test'], w.pool.executor.records['test']
            c.finish(h)

    def test_stalled_process_reaped_and_replaced(self):
        import sys
        from contextlib import contextmanager
        from regen.management.workers import ModelWorker, ProgressWatch

        @contextmanager
        def launch(*args):
            script = """import time
print('{"type":"turn.started"}', flush=True)
print('{"type":"error","message":"Reconnecting..."}', flush=True)
time.sleep(30)"""
            yield [sys.executable, '-c', script], None

        poll = ProgressWatch.poll

        def advance(watch, now, progress, busy):
            return poll(watch, now + 901 if now-watch.last > .4 else now, progress, busy)

        with self.campaign() as c, patch.object(ModelWorker, 'launch', launch), patch.object(
                ProgressWatch, 'poll', advance), patch('regen.management.workers.subprocess.run'):
            h = c.dispatch(reserve_budget=True)
            c._work(h, ModelWorker('offline', {}), '', 5)
            self.assertFalse(c.stopping.is_set())
            self.assertEqual(c.budget.unknown_usage()[0]['id'], h.session.worker_id)
            self.assertIn('worker_stalled', [e['kind'] for e in c.journal.events])
            self.assertIn('A', c.scheduler.deferred_until)
            self.assertIsNone(h.workspace.meta['active_worker_id'])
