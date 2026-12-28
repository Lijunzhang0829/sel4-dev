"""Host staging never copies sealed heap bytes on a compatible filesystem."""
import errno
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from .restore import stage_work
from .tooling.vero.isabelle.campaign_log import recovery_index, sha
from .work import heaps


class LocalHeap(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.src = self.base/'original'
        self.image = self.add('a')
        self.digest = sha(self.image)

    def add(self, char):
        folder = self.src/'work/state/refine/runs'/(char*32)
        image = folder/'heap/ml/PM_Warm'
        image.parent.mkdir(parents=True)
        image.write_bytes(b'heap')
        image.chmod(0o444)
        (folder/'result.json').write_text(json.dumps(dict(heap_sha256=sha(image))))
        (folder/'manifest.json').write_text('{}')
        return image

    def stage(self, source, name):
        target = self.base/name
        (target/'log').mkdir(parents=True)
        transfers = stage_work(source,target,recovery_index(source/'work/state/refine'))
        return target,target/self.image.relative_to(self.src),list(transfers.values())

    def test_multiple_generations_and_eviction(self):
        first,image,methods = self.stage(self.src,'first')
        self.assertEqual(methods,['hardlink'])
        self.assertTrue(image.samefile(self.image))
        second,reused,methods = self.stage(first,'second')
        self.assertEqual(methods,['hardlink'])
        self.assertTrue(reused.samefile(self.image))
        self.assertTrue(heaps.local_object(reused,self.digest))
        self.assertFalse(heaps.local_object(reused,'0'*64))
        self.assertEqual(reused.resolve(),second/'log/heap-objects'/self.digest)
        # Evict the run reference only. No unlink through the object symlink.
        new = reused.parents[3]/('b'*32)/'heap/ml/PM_Warm'
        new.parent.mkdir(parents=True)
        new.write_bytes(b'other')
        with patch.object(heaps.tr,'emit'):
            heaps.retain(new,(1,10),lambda:None)
        self.assertFalse(reused.is_symlink())
        self.assertEqual(sha(self.image),self.digest)
        self.assertEqual(sha(image),self.digest)

    def test_lost_reference_recovered_by_digest(self):
        source,ref,_ = self.stage(self.src,'first')
        index = recovery_index(source/'work/state/refine')
        ref.unlink()
        dest = self.base/'next'
        (dest/'log').mkdir(parents=True)
        methods = stage_work(source,dest,index)
        self.assertEqual(list(methods.values()),['hardlink'])
        self.assertTrue((dest/self.image.relative_to(self.src)).samefile(self.image))

    def test_one_object_for_identical_content(self):
        self.add('b')
        root,_,methods = self.stage(self.src,'one')
        self.assertEqual(sorted(methods),['deduplicated','hardlink'])
        self.assertEqual(len(list((root/'log/heap-objects').iterdir())),1)

    def test_cross_device_fallback(self):
        with patch('regen.v5.restore.os.link',side_effect=OSError(errno.EXDEV,'different mounts')):
            _,image,methods = self.stage(self.src,'copy')
        self.assertEqual(methods,['copy'])
        self.assertEqual(sha(image),self.digest)
        self.assertFalse(image.samefile(self.image))
        self.assertTrue(heaps.local_object(image,self.digest))

    def test_writable_source_never_shared(self):
        self.image.chmod(0o644)
        _,image,methods = self.stage(self.src,'private')
        self.assertEqual(methods,['copy'])
        self.image.write_bytes(b'changed')
        self.assertEqual(sha(image),self.digest)

    def test_invalid_binding_never_used_as_path(self):
        index = recovery_index(self.src/'work/state/refine')
        index['objects']['a'*32]['sha256'] = '../arbitrary'
        with self.assertRaisesRegex(ValueError,'Invalid heap'):
            stage_work(self.src,self.base/'bad',index)

    def test_legacy_copy_without_index(self):
        target = self.base/'legacy'
        self.assertFalse(stage_work(self.src,target,{}))
        self.assertFalse((target/self.image.relative_to(self.src)).samefile(self.image))
