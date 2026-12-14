"""Fault injection at dispatch, billing, cooldown and receipt boundaries."""
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from regen.management.campaign import Campaign
from regen.management.pricing import planner_receipts
from regen.tests.construction.test_theory_construction import _mock_checker_factory, _MockProofEvaluator
from regen.tests.management.fixtures import bundle


class RecoveryBoundaries(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.plan = bundle(self.base, {'A': ['a']})
        self.factory = _mock_checker_factory(_MockProofEvaluator())

    def campaign(self, name='run', **options):
        return Campaign(self.base / name, self.plan, self.factory, workers=1, **options)

    def test_started_without_recorded_pid_never_refunded(self):
        with self.campaign(limits={'max_dispatches': 1}) as c:
            heartbeat = c.budget.heartbeat
            seen = []

            def lose_pid(key=None, pid=None, **kwargs):
                if pid:
                    seen.append(pid)
                    raise sqlite3.OperationalError('lost PID write')
                return heartbeat(key, pid, **kwargs)

            with patch.object(c.budget, 'heartbeat', side_effect=lose_pid):
                result = c.run(['python', '-c', 'pass'])
            self.assertEqual(len(seen), 1)
            self.assertEqual(result['status'], 'partial')
            self.assertEqual(c.budget.pending()[0]['launch_state'], 'launching')
            self.assertTrue(c.budget.dispatch_limit_reached())
        with self.assertRaisesRegex(RuntimeError, 'Unclosed'):
            self.campaign(resume=True, limits={'max_dispatches': 1})

    def test_reservation_and_exec_failure_are_refundable(self):
        opts = dict(limits={'max_dispatches': 1})
        with self.campaign(**opts) as c:
            c.dispatch(reserve_budget=True)
        with self.campaign(resume=True, **opts) as c:
            self.assertFalse(c.budget.pending())
            with patch('regen.management.workers.isolated_command', return_value=['/no/such/client']):
                self.assertEqual(c.run(['unused'])['status'], 'blocked')
            self.assertFalse(c.budget.pending())
            self.assertFalse(c.budget.dispatch_limit_reached())

    def test_rate_limit_journal_failure_replayed_once(self):
        cmd = [sys.executable, '-c', """
print('{"type":"turn.started"}')
print('{"type":"turn.failed","error":{"status":429}}')
"""]
        for retries in (0, 1):
            name = str(retries)
            opts = dict(rate_limit_retries=retries, rate_limit_backoff=60.)
            with self.subTest(retries=retries), self.campaign(name, **opts) as c:
                add = c.journal.add

                def interrupt(kind, **fields):
                    if kind.startswith('worker_rate_limit'):
                        raise OSError('interrupted after receipt')
                    return add(kind, **fields)

                with patch.object(c.journal, 'add', side_effect=interrupt), \
                        patch('regen.management.workers.isolated_command', return_value=cmd):
                    with self.assertRaisesRegex(OSError, 'interrupted after receipt'):
                        c.run(cmd)
                self.assertFalse(c.budget.pending())
                decision, = c.budget.rate_limit_decisions()
            for _ in range(2):
                with self.campaign(name, resume=True, **opts) as c:
                    events = [e for e in c.journal.events if e.get('operation') == decision['operation']]
                    self.assertEqual(len(events), 1)
                    self.assertIsNone(c.dispatch())
                    if retries:
                        self.assertEqual(c.scheduler.next_deferred_wakeup(), decision['retry_at_unix'])
                    else:
                        self.assertIn('rate_limited', c.scheduler.blocked['A'])

    def test_cooldown_expires_between_dispatch_and_idle_check(self):
        with self.campaign(limits={'max_dispatches': 1}) as c:
            c.scheduler.defer('A', 10.)
            ticks = iter([9.999, 10.001])
            c.scheduler.time_fn = lambda: next(ticks, 10.002)
            cmd = [sys.executable, '-c', """print('{"type":"turn.completed","usage":{"input_tokens":3}}')"""]
            with patch('regen.management.workers.isolated_command', return_value=cmd):
                result = c.run(cmd)
            self.assertEqual(c.budget.tokens(), 3)
            self.assertEqual(result['reasons'], {'A': 'max_dispatches'})

    def test_library_retry_cannot_hide_expiring_cooldown(self):
        with self.campaign(limits={'max_dispatches': 1}) as c:
            c.pending_library.add('A')
            c.scheduler.defer('A', 10.)
            ticks = iter([9.999, 10.001])
            c.scheduler.time_fn = lambda: next(ticks, 10.002)
            cmd = [sys.executable, '-c', """print('{"type":"turn.completed","usage":{"input_tokens":3}}')"""]
            with patch.object(c, 'reconcile_library', side_effect=[sqlite3.OperationalError('busy'), None]), \
                    patch('regen.management.workers.isolated_command', return_value=cmd):
                result = c.run(cmd)
            self.assertEqual(c.budget.tokens(), 3)
            self.assertEqual(result['reasons'], {'A': 'max_dispatches'})

    def test_planning_needs_complete_matching_metadata(self):
        directory = self.base / 'transcript'
        directory.mkdir()
        raw = b'{"type":"turn.completed","usage":{"input_tokens":7}}\n'
        (directory / 'one.ndjson').write_bytes(raw)
        full = dict(state='complete', returncode=0, raw_sha256=hashlib.sha256(raw).hexdigest(),
                    timed_out=False)
        for meta in [None, {}, *[{k: v for k, v in full.items() if k != field} for field in full], full]:
            if meta is not None:
                (directory / 'one.meta.json').write_text(json.dumps(meta))
            result = planner_receipts(self.base, 'gpt-6.2-sol')
            self.assertEqual(result['receipts_complete'], meta == full)
            self.assertEqual(result['observed_usage']['input_tokens'], 7)
            self.assertEqual(result['confirmed_usage']['input_tokens'], 7 if meta == full else 0)

    def test_wait_excludes_lookup_and_counts_native_lease_only(self):
        with self.campaign() as c:
            h = c.dispatch()
            clock = [0.]
            h._clock = lambda: clock[0]

            def lookup(*args, **kwargs):
                clock[0] += 7
                if kwargs['native_rerank'] and clock[0] > 7:
                    with c.pool.resources.lease(h.workspace.checker):
                        clock[0] += 2
                return {'cards': []}

            with patch.object(c.library, 'query', side_effect=lookup):
                for expected in (0, 2):
                    result = h.handle(dict(action='lib_query', params=dict(entry_id='a', native_rerank=True)))
                    self.assertTrue(result['ok'], result)
                    self.assertEqual(h.snapshot_waiting_checker_seconds(), expected)
