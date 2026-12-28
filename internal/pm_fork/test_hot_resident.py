"""Tests for bundling a v5 checkpoint and installing it in a fresh fork."""
from copy import deepcopy
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

from regen.v5.tooling.vero.isabelle.campaign_log import recovery_index
from regen.v5.work import native

from . import hot_resident as hot


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else native.encode(data))
    return native.sha_file(path)


class HotResidentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.stage, self.cache = root/'branch', root/'cache'
        self.home = self.stage/hot.HOME
        self.runs = self.home/'runs'
        self.runs.mkdir(parents=True)
        self.run = 'a'*32
        self.inv = native.Inventory.__new__(native.Inventory)
        self.inv.runs = self.runs
        self.inv.scope = 'refine'
        self.inv.index = self.home/'selected.json'
        lib = dict(arch=False, imports=[], aux='lemma l: True by simp')
        self.selected = dict(c0001=dict(imports=[], aux='', proof='by simp', libraries=[lib]),
                             c0002=dict(imports=['c0001'], aux='', proof='by simp'))
        self.inv.by_id = {k: dict(name=k, id=k, statement=f'lemma {k}: True', context=[])
                          for k in self.selected}
        self.inv.spec = dict(benchmark_id='test', base_import='Base', contracts=list(self.inv.by_id.values()))
        self.cp = dict(verified_targets=2, image_digest='image', internal_snapshot='s',
                       heap_policy=dict(max_count=3, max_gib=8, min_reuse=3),
                       recovery=dict(probes={'probe': 'witness'}, heaps={'old': {}}, objects={}),
                       selected_sha256=put(self.inv.index, self.selected),
                       benchmark_sha256=put(self.stage/'task/benchmark.json', self.inv.spec))
        self.env = self.stage/'parent-log/environment-manifest.json'
        put(self.env, dict(image_digest='image', files={'/parent-heaps/test/Semantic_Base': 'base',
                                                      '/workspace/verification/isabelle/bin/isabelle': 'bin'}))
        self.parent = native.tr.fingerprint(['image', 'bin', {'Semantic_Base': 'base'}])

    def bundle(self, roots):
        files, ids = self.inv.sources(self.selected, roots)
        inputs = {k: self.selected[k] for k in ids}
        if len(roots) < len(self.selected):
            self.cp['internal_resident'] = dict(ids=roots, libraries=1, checkpoint=None,
                    selection_hash=native.tr.fingerprint(native.routing.versions(ids, inputs)))
        job = self.stage.parent/'disposable'/self.run
        hashes = {k: put(job/'repo'/k, v) for k, v in files.items()}
        put(job/'heap/ROOT', hot.ROOT)
        digest = put(job/'heap/test/PM_Warm', b'fixture')
        put(job/'result.json', dict(benchmark_id='test', run=self.run, operation='checkpoint',
            roots=roots, ids=ids, status='passed', returncode=0, heap_sha256=digest,
            heap_bytes=7, source_sha256=native.digest(native.encode(hashes)), parent_identity=self.parent))
        put(job/'manifest.json', dict(inputs=inputs, files=hashes))
        info = hot._copy(job, self.cache/'run', self.cp, hot._plan(self.stage, self.cp),
                         self.run, 'test', self.parent)
        put(self.cache/'info.json', info)

    def test_v5_candidate_and_pinned_coverage(self):
        self.bundle(sorted(self.selected))
        result = hot.import_cache(self.stage, self.cache, self.cp)
        self.assertNotIn('internal_resident', self.cp)
        self.assertEqual(self.cp['recovery']['probes'], {'probe': 'witness'})
        self.assertIn('old', self.cp['recovery']['heaps'])
        index = recovery_index(self.home)
        for key in ('objects', 'heaps'):
            self.assertEqual(index[key][self.run], self.cp['recovery'][key][self.run])
        v5 = Path(native.__file__).parents[1]
        with patch.object(sys, 'path', [str(v5/'work'), *sys.path]), patch.dict(sys.modules):
            loader = runpy.run_path(str(v5/'prewarm/load.py'))
            self.assertEqual(loader['candidates'](self.inv, self.cp, self.selected), [self.run])
        with (patch.object(native, 'platform_id', return_value='test'),
              patch.object(native, 'parent_identity', return_value=self.parent),
              patch.object(native.tr, 'emit')):
            heap, pinned = native.checkpoint(self.inv, self.run)
            self.assertEqual(pinned.keys(), self.selected.keys())
            self.assertEqual(result['selection_hash'], native.tr.fingerprint(pinned))
            self.assertFalse((heap/'test/PM_Warm').stat().st_mode & 0o222)
            self.assertFalse((heap/'test/PM_Warm').samefile(self.cache/'run/heap/test/PM_Warm'))
            # Edited pinned roots cannot use stale theories with automatic routing.
            with patch.object(native.routing, 'residents', return_value=[(None, {'pinned': pinned}, None)]):
                with native.routing.route(self.home, {'c0001': 'edited'}, ['c0001'], 5, auto=True) as route:
                    self.assertIsNone(route)

    def test_recorded_closure_and_collision(self):
        self.bundle(['c0001'])
        result = hot.import_cache(self.stage, self.cache, self.cp)
        self.assertEqual(result['targets'], 1)
        self.assertEqual(self.cp['internal_resident']['checkpoint'], self.run)
        self.assertEqual(self.cp['verified_targets'], 2)
        with self.assertRaisesRegex(ValueError, 'already exists'):
            hot.import_cache(self.stage, self.cache, self.cp)

    def test_reject_tampering_before_publication(self):
        self.bundle(['c0001'])
        for rel in ['heap/ROOT', 'heap/test/PM_Warm', 'repo/Goal_c0001.thy', 'manifest.json', 'result.json']:
            with self.subTest(rel=rel):
                path = self.cache/'run'/rel
                data = path.read_bytes()
                path.chmod(0o644)
                path.write_bytes(data+b' ')
                before = deepcopy(self.cp)
                with self.assertRaises(ValueError):
                    hot.import_cache(self.stage, self.cache, self.cp)
                self.assertEqual(before, self.cp)
                self.assertEqual(list(self.runs.iterdir()), [])
                path.write_bytes(data)
        image = self.cache/'run/heap/test/PM_Warm'
        original = image.rename(image.with_suffix('.old'))
        image.symlink_to(original)
        with self.assertRaisesRegex(ValueError, 'Unsafe'):
            hot.import_cache(self.stage, self.cache, self.cp)

    def test_reject_wrong_snapshot_parent_closure_or_policy(self):
        self.bundle(['c0001'])
        cp = self.cp
        for bad in [dict(cp, internal_snapshot='another'),
                    dict(cp, selected_sha256='changed'),
                    dict(cp, heap_policy=dict(max_count=0, max_gib=8)),
                    dict(cp, internal_resident=dict(cp['internal_resident'], ids=['c0002'])),
                    dict(cp, internal_resident=dict(cp['internal_resident'], selection_hash='wrong'))]:
            with self.assertRaises(ValueError):
                hot.import_cache(self.stage, self.cache, bad)
        env = json.loads(self.env.read_bytes())
        env['files']['/parent-heaps/test/Semantic_Base'] = 'new'
        put(self.env, env)
        with self.assertRaisesRegex(ValueError, 'source closure'):
            hot.import_cache(self.stage, self.cache, cp)
        self.assertEqual(list(self.runs.iterdir()), [])
