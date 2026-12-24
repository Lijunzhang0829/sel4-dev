import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from .restore import retire_checkers
from .work import heaps, native


class HeapPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        mock = patch.object(heaps.tr, 'emit')
        self.emit = mock.start()
        self.addCleanup(mock.stop)

    def image(self, index):
        work = self.root/f'{index:032x}'
        image = work/'heap/ml/PM_Warm'
        image.parent.mkdir(parents=True)
        image.write_bytes(b'heap')
        native.atomic(work/'result.json', {'theory_seconds': {'a': 1.5}})
        native.atomic(work/'heap-stats.json', {'last_used_ns': index})
        return image

    def test_admission(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(heaps.policy(3), (3, 8*2**30))
            with self.assertRaises(ValueError):
                heaps.policy(2)
            os.environ.update(PM_HEAP_MAX_COUNT='1', PM_HEAP_MAX_GIB='0.5', PM_HEAP_MIN_REUSE='1')
            self.assertEqual(heaps.policy(1), (1, 2**29))

    def test_lru_by_usage_and_unique_credit(self):
        a, b, c = map(self.image, range(3))
        work = a.parents[2]
        for service in ('x', 'x', 'y'):
            heaps.hit(work, service, ['a', 'b'], native.atomic)
        self.assertEqual(heaps.stats(work)['hits'], 3)
        self.assertEqual(heaps.stats(work)['estimated_saved_s'], 3)
        heaps.retain(c, (2, 100), lambda: None)
        self.assertFalse(b.exists())
        self.assertTrue((b.parents[2]/'result.json').exists())
        self.assertTrue(a.exists() and c.exists())

    def test_pinned_quota(self):
        a, b, c = map(self.image, range(3))
        with heaps.lease(self.root, b.parents[2].name):
            with self.assertRaises(ValueError):
                heaps.retain(c, (1, 100), lambda: None)
            self.assertTrue(a.exists() and b.exists())
            heaps.retain(c, (10, 8), lambda: None)
            self.assertFalse(a.exists())
            self.assertTrue(b.exists())
        heaps.retain(c, (1, 4), lambda: None)
        self.assertFalse(b.exists())
        with self.assertRaises(ValueError):
            heaps.retain(c, (3, 3), lambda: None)

    def test_failed_publication_keeps_previous_heap(self):
        old, image = map(self.image, (1, 2))
        def fail():
            self.assertTrue(old.is_file())
            raise OSError("disk full")
        with self.assertRaisesRegex(OSError, "disk full"):
            heaps.retain(image, (1, 100), fail)
        self.assertTrue(old.is_file())
        heaps.retain(image, (1, 100), lambda: self.assertTrue(old.is_file()))
        self.assertFalse(old.exists())

    def test_resume_policy(self):
        from .tooling.vero.isabelle.campaign_log import heap_policy
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(heap_policy({}), heap_policy(None))
            for key in ("PM_HEAP_MAX_COUNT", "PM_HEAP_MAX_GIB", "PM_HEAP_MIN_REUSE"):
                with patch.dict(os.environ, {key: "1"}):
                    with self.assertRaisesRegex(ValueError, "differs"):
                        heap_policy({})
                    frozen = heap_policy(None)
                    self.assertEqual(heap_policy({"heap_policy": frozen}), frozen)
                with self.assertRaisesRegex(ValueError, "differs"):
                    heap_policy({"heap_policy": frozen})

    def test_restore_all_lanes(self):
        state = self.root/'refine'
        state.mkdir()
        for name in ('service.json', 'service-11.json', 'service.previous.1.json', 'service-other.json'):
            (state/name).touch()
        lanes = ['probe', 'probe-long', 'probe-11']
        for lane in lanes:
            folder = self.root/lane
            folder.mkdir()
            for name in ('request', 'generation', 'prefixes.json', 'server.log', 'stop', 'diagnostic.log'):
                (folder/name).touch()
        retire_checkers(self.root, 2)
        for lane in lanes:
            self.assertEqual({p.name for p in (self.root/lane).iterdir() if '.previous.' not in p.name},
                             {'diagnostic.log'})
        self.assertEqual({p.name for p in state.iterdir()}, {'service.previous.2.json',
                         'service-11.previous.2.json', 'service.previous.1.json', 'service-other.json'})
        (self.root/'probe-7').symlink_to(state)
        with self.assertRaises(ValueError):
            retire_checkers(self.root, 3)
