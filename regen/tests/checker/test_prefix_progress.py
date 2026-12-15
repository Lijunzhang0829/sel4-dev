"""D2. Elapsed prefix time and absence of progress are different limits."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from regen.checker.batch_checker import BatchWorker


class PrefixProgress(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w = self.worker = BatchWorker.__new__(BatchWorker)
        w.root = Path(tmp.name)
        (w.root / 'worker.log').touch()
        w.name = 'prefix'
        w._progress_tokens = {'startup': 'token'}
        w.process = Mock()
        w.process.poll.return_value = None
        w.prefix_timeout = None
        w.checker = SimpleNamespace(timeout=300, prefix_idle_seconds=900)
        w.close = Mock()
        self.now = 0
        self.ready = w.root / 'ready'

    def simulate(self, advancing):
        def advance(_):
            self.now += 450
            if self.now == 1800:
                self.ready.touch()

        def progress(*args):
            return dict(stage='prefix_execute', command='apply',
                        line=self.now if advancing else 1)

        with patch('regen.checker.native_progress.read_progress', progress), \
                patch('regen.checker.batch_checker.time') as clock:
            clock.monotonic.side_effect = lambda: self.now
            clock.sleep.side_effect = advance
            self.worker._wait(self.ready)

    def test_advancing_prefix_over_900_seconds(self):
        self.simulate(True)
        self.worker.close.assert_not_called()
        self.assertTrue(self.ready.is_file())

    def test_stalled_prefix_only(self):
        with self.assertRaises(TimeoutError) as caught:
            self.simulate(False)
        self.assertTrue(caught.exception.prefix_stalled)
        self.assertEqual(caught.exception.timeout_scope, 'prefix-startup')
        self.worker.close.assert_called_once()
