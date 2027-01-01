"""These tests also run in a standalone export without ProofMason."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from stage import stage, verify, MODULES, PROFILES
from core.contracts import plan, dependencies
from core.workspace import publish


class Split(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_dependency_order(self):
        spec = dict(contracts=[{'id':'a'}, {'id':'b'}])
        batch = {'a':dict(proof='P', imports=['b'], aux='')}
        with self.assertRaises(ValueError):
            plan(spec,batch)
        batch['b'] = dict(proof='Q', imports=[], aux='')
        self.assertEqual([g['id'] for g,_ in plan(spec,batch)],['b','a'])
        batch['b']['imports']=['a']
        with self.assertRaises(ValueError):
            plan(spec,batch)
        self.assertEqual(dependencies({'a'}, {}, ['a'], unfilled=True),['a'])
        with self.assertRaises(ValueError):
            dependencies({'a','b'}, {'a':batch['a']}, ['a'], unfilled=True)

    def test_failed_publish_never_exposes_workspace(self):
        dest = self.root/'stage'
        with self.assertRaises(ValueError):
            with publish(dest) as temp:
                (temp/'leak').symlink_to(ROOT)
        self.assertFalse(dest.exists())

    def test_isolated_backends(self):
        for key in MODULES:
            dest = self.root/key
            stage(key,dest)
            verify(dest)
            for f in ['basic_cli.py','contracts.py','binding.py','partial.py','pm']:
                self.assertEqual((dest/'basic'/f).read_bytes(),(ROOT/'core'/f).read_bytes())
            self.assertEqual((dest/'basic/query.py').exists(),key=='coq')
            self.assertFalse((dest/'work').exists())
            with self.assertRaises(FileExistsError):
                stage(key,dest)
            (dest/'basic/backend.py').write_text('changed')
            with self.assertRaises(ValueError):
                verify(dest)

    @unittest.skipUnless(os.getenv('RQ1_DATA'), 'supply RQ1_DATA for pinned inputs')
    def test_all_profiles(self):
        total = 0
        for key in PROFILES:
            dest = self.root/key
            stage(key,dest,os.environ['RQ1_DATA'])
            verify(dest)
            spec = json.loads((dest/'task/benchmark.json').read_bytes())
            total += len(spec['contracts'])
            if key=='echronos':
                self.assertEqual(spec['profile']['revision'],'og-index-v2')
            self.assertEqual((dest/'work/contracts.py').read_bytes(),
                             (ROOT/'core/contracts.py').read_bytes())
            for name in ['board.py','manager.py','probe_manager.py','proof_library.py',
                         'head_order.py','reuse_extension.py']:
                self.assertFalse((dest/'work'/name).exists())
            for op in ['tasks','library','plan','board','handoff']:
                r = subprocess.run([dest/'work/pm',op],capture_output=True,
                                   env={'PATH':os.environ['PATH'],'PYTHONDONTWRITEBYTECODE':'1'})
                self.assertNotEqual(r.returncode,0)
                self.assertNotIn(b'Traceback',r.stderr)
            verify(dest)
        self.assertEqual(total,938)


if __name__ == '__main__':
    unittest.main()
