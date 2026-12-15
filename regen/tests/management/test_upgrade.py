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
