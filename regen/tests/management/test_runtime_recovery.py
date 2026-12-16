"""Faults at worker recovery, filesystem admission and checkpoint boundaries."""
from contextlib import closing, contextmanager
from io import BytesIO
import errno
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from regen.management.campaign import Campaign
from regen.management.storage import capacity_error, storage_pressure, storage_usage
from regen.management.workers import ModelWorker, UsageStream
from regen.tests.construction.test_theory_construction import _MockProofEvaluator, _mock_checker_factory
from regen.tests.management.fixtures import bundle


class RuntimeRecovery(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp) / 'run'
        self.plan = bundle(Path(tmp), {'A': ['a'], 'B': ['b']})
        self.factory = _mock_checker_factory(_MockProofEvaluator())

    def campaign(self, **options):
        return Campaign(self.root, self.plan, self.factory, workers=1, **options)

    def test_stalls_across_restarts_keep_cooldown_and_exhaustion(self):
        with self.campaign() as c:
            c.scheduler.time_fn = lambda: 100
            c._defer_stall('A', 'a1')
        with self.campaign(resume=True) as c:
            c.scheduler.time_fn = lambda: 150
            c._defer_stall('B', 'b1')
            self.assertEqual(c._cooldown_until, 210)
        with self.campaign(resume=True) as c:
            self.assertEqual(c._cooldown_until, 210)
            c.scheduler.time_fn = lambda: 220
            c._defer_stall('A', 'a2')
            self.assertEqual(c.scheduler.deferred_until['A'], 340)
            c._defer_stall('A', 'a3')
        with self.campaign(resume=True) as c:
            c._defer_stall('A', 'a4')
        with self.campaign(resume=True) as c:
            self.assertEqual(c.scheduler.blocked['A'], 'worker stall retries exhausted')
            self.assertNotIn('A', list(c.scheduler.candidates(include_deferred=True)))

    def test_successful_retry_resets_count_and_records_ready_delay(self):
        with self.campaign() as c:
            c.scheduler.time_fn = lambda: 100
            c._defer_stall('A', 'a1')
        with self.campaign(resume=True) as c:
            c.scheduler.time_fn = lambda: 165
            harness = c.dispatch('A')
            with patch('regen.management.campaign.run_worker'):
                c._work(harness, None, '', 50)
        with self.campaign(resume=True) as c:
            self.assertNotIn('A', c._stall_attempts)
            self.assertNotIn('A', c._recent_stalls)
            self.assertNotIn('A', c._retry_due)
        with closing(sqlite3.connect(self.root / 'telemetry.sqlite')) as db:
            retry, = db.execute("SELECT payload FROM events WHERE kind='worker_retry_started'")
        self.assertEqual(json.loads(retry[0])['ready_wait_seconds'], 35)

    def test_reconnection_is_observed_separately_from_progress_and_billing(self):
        stream = UsageStream()
        stream.drain(BytesIO(b'{"type":"turn.started"}\n'
                             b'{"type":"error","message":"Reconnecting... 1/5"}\n'
                             b'{"type":"error","message":"Reconnecting... 2/5"}\n'), eof=False)
        self.assertEqual((stream.reconnects, stream.recovered_streams, stream.activity), (2, 0, 0))
        self.assertTrue(stream.transport_failure)
        stream.drain(BytesIO(b'{"type":"item.completed","item":{"type":"command_execution"}}\n'
                             b'{"type":"turn.completed","usage":{"input_tokens":11}}\n'), eof=True)
        self.assertEqual((stream.reconnects, stream.recovered_streams, stream.activity), (2, 1, 2))
        self.assertFalse(stream.transport_failure)
        self.assertEqual(stream.usage['input_tokens'], 11)

    def _disconnect_after_confirmed_turn(self, limits):
        @contextmanager
        def launch(*args):
            script = """print('{"type":"turn.started"}')
print('{"type":"turn.completed","usage":{"input_tokens":9}}')
print('{"type":"turn.started"}')
print('{"type":"turn.failed","error":{"message":"network disconnected after 429 ms"}}')
raise SystemExit(1)"""
            yield [sys.executable, '-c', script], None

        c = self.enterContext(self.campaign(limits=limits))
        harness = c.dispatch('A', reserve_budget=True)
        with patch.object(ModelWorker, 'launch', launch), patch('regen.management.workers.subprocess.run'):
            c._work(harness, ModelWorker('offline', {}), '', 5)
        self.assertEqual(c.budget.tokens(), 9)
        self.assertEqual(c.budget.rate_limit_decisions(), [])
        self.assertIn('worker_transport_exit', [event['kind'] for event in c.journal.events])
        self.assertIsNone(harness.workspace.meta['active_worker_id'])
        return c

    def test_terminal_disconnect_retries_under_wall_budget_with_unknown_tail(self):
        c = self._disconnect_after_confirmed_turn({'wall_seconds': 300})
        self.assertEqual(len(c.budget.unknown_usage()), 1)
        self.assertIn('A', c.scheduler.deferred_until)
        self.assertFalse(c.stopping.is_set())

    def test_terminal_disconnect_keeps_strict_budget_pending(self):
        c = self._disconnect_after_confirmed_turn({'wall_seconds': 300, 'tokens': 100})
        self.assertEqual(len(c.budget.pending()), 1)
        self.assertFalse(c.budget.unknown_usage())
        self.assertTrue(c.stopping.is_set())

    def test_storage_groups_by_device_and_skips_unsupported_inode_count(self):
        devices = storage_usage({'campaign': self.root.parent, 'temporary': self.root.parent})
        mount, = devices.values()
        self.assertEqual(mount['roles'], ['campaign', 'temporary'])
        small = dict(roles=['temporary'], free=2**29, total=2**30, inodes=None, total_inodes=0)
        self.assertEqual(storage_pressure(small, {}), 'ok')
        self.assertEqual(storage_pressure(dict(small, free=0), {}), 'stop')

    def test_probe_and_import_telemetry_link_to_check_and_background_job(self):
        with self.campaign() as c:
            harness = c.dispatch()
            c.telemetry.tool(harness, 'check_probe', {'target_entry_id': 'a'},
                             dict(ok=True, data=dict(status='red', source_sha256='abc')), 10, 2)
            c.telemetry.tool(harness, 'request_import', {'provider_theory': 'B'},
                             dict(ok=True, data=dict(status='importing', request_id='r', job_id='job')), 15, 2)
            c.finish(harness)
        with closing(sqlite3.connect(self.root / 'telemetry.sqlite')) as db:
            rows = db.execute("SELECT task_id, payload FROM events WHERE kind='tool' ORDER BY seq").fetchall()
        events = {json.loads(raw)['action']: (task, json.loads(raw)) for task, raw in rows}
        probe = events['check_probe'][1]
        self.assertEqual((probe['target_entry_id'], probe['status'], probe['source_sha256']), ('a', 'red', 'abc'))
        job, request = events['request_import']
        self.assertEqual((job, request['provider'], request['request_id']), ('job', 'B', 'r'))

    def test_inode_floor_on_second_device_pauses_before_dispatch(self):
        healthy = dict(roles=['campaign'], free=60 * 2**30, total=120 * 2**30,
                       inodes=500000, total_inodes=1000000)
        low = dict(healthy, roles=['docker'], inodes=80)
        limits = {'disk_floor_inodes': 100}
        with self.campaign(limits=limits) as c, patch(
                'regen.management.campaign.storage_usage', return_value={1: healthy, 2: low}):
            result = c.run(['never-start'])
            self.assertEqual(result['pause_reason'], 'disk_floor')
            self.assertFalse(c.stopping.is_set())
            self.assertFalse(c.budget.pending())
            self.assertFalse([e for e in c.journal.events if e['kind'] == 'dispatch'])
        with self.campaign(resume=True, limits=limits) as c:
            self.assertFalse(c.pausing)
            self.assertEqual(storage_pressure(dict(low, inodes=0), limits), 'stop')

    def test_resume_defers_pending_import_and_seal_if_low_on_space(self):
        with self.campaign() as c:
            seal = c.workspaces['A']
            c.journal.add('sealing', theory='A', tx_id='seal',
                          head=seal.journal.replay_snapshot()['commit_id'],
                          draft=seal.current_draft_sha256())
            consumer = c.workspaces['B']
            consumer.meta.update(schedule_state='importing', active_worker_id='job',
                                 pending_import={'request_id': 'retry-me'})
            consumer._save_meta()
        with patch.object(Campaign, 'start_seal') as seal, patch('regen.management.import_jobs.start') as start:
            with patch('shutil.disk_usage') as usage:
                usage.return_value.free = 10 * 2**30
                with self.campaign(resume=True) as c:
                    self.assertTrue(c.pausing)
                    self.assertIsNone(c.dispatch())
                    self.assertEqual(c.run(['never-start'])['pause_reason'], 'disk_floor')
                    start.assert_not_called()
                    seal.assert_not_called()
            with self.campaign(resume=True) as c:
                self.assertFalse(c.pausing)
                seal.assert_called_once_with(c.workspaces['A'])
                start.assert_called_once_with(c, c.workspaces['B'])

    def test_storage_failure_during_worker_keeps_receipt_and_uncertain_tail(self):
        with self.campaign(limits={'wall_seconds': 300}) as c:
            harness = c.dispatch('A', reserve_budget=True)
            key = harness.session.worker_id
            c.budget.mark_launching(key)
            c.budget.heartbeat(key, 1234, observed_usage=dict(input_tokens=7),
                               turn=(1, dict(input_tokens=7)))
            with patch('regen.management.campaign.run_worker', side_effect=OSError(errno.EDQUOT, 'quota')):
                c._work(harness, None, '', 50)
            self.assertEqual(c.pause_reason, 'storage_full')
            self.assertTrue(c.stopping.is_set())
            self.assertNotIn('A', c.scheduler.blocked)
            self.assertEqual(c.budget.tokens(), 7)
            self.assertEqual([op['id'] for op in c.budget.pending()], [key])

    def test_full_database_or_snapshot_never_claims_success(self):
        self.assertEqual(capacity_error(sqlite3.OperationalError('database or disk is full')), 'SQLITE_FULL')
        self.assertIsNone(capacity_error(sqlite3.OperationalError('database is locked')))
        with self.campaign() as c:
            c.pause('requested')
            with patch('regen.management.snapshots.freeze', side_effect=OSError(errno.ENOSPC, 'full')):
                with self.assertRaises(OSError):
                    c.run(['never-start'])
            self.assertTrue(c.stopping.is_set())
            self.assertFalse([e for e in c.journal.events if e['kind'] == 'cutoff'])
        with self.campaign(resume=True) as c:
            c.budget.open_segment()
            state, = c.budget.db.execute('SELECT disposition FROM segments WHERE id=1').fetchone()
            self.assertEqual(state, 'pending_review')
