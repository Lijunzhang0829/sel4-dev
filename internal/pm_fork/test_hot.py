"""End-to-end binding and import tests with small fixture heap bytes."""
from copy import deepcopy
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from . import hot, test_hot_resident
from .store import digest, encode

put = test_hot_resident.put


class HotPackTests(unittest.TestCase):
    def setUp(self):
        fixture = test_hot_resident.HotResidentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.bundle(['c0001'])
        self.stage, self.cp = stage, cp = fixture.stage, fixture.cp
        self.cache = stage.parent/'private'
        self.cache.mkdir(mode=0o700)
        pack = self.cache/'stage'
        pack.mkdir(mode=0o700)
        fixture.cache.rename(pack/'resident')
        source = Path(hot.hot_resident.native.__file__).parents[1]
        tools = {}
        for name in [*hot.CHECKERS, 'task/prewarm/start.py', 'work/board.py']:
            path = stage/name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source/name.replace('task/prewarm/', 'prewarm/'), path)
            tools[name] = hot.sha(path)
        arc = {'cutoff/selected.json': put(stage/'parent-log/cutoff/selected.json', fixture.selected),
               'environment-manifest.json': hot.sha(fixture.env)}
        cp.update(tools=tools, internal_changes=[], invocations=1,
                  previous_archive_sha256=put(stage/'parent-log/archive.json', arc))
        keys = dict(generation='v1', keys=['1'*64, '2'*64])
        index = stage/'work/state/probe/prefixes.json.previous.1'
        cp['recovery']['probes']['probe'] = put(index, keys)
        self.probe = 'probes/probe/test/PM_Probe'
        put(pack/self.probe, b'real-or-fake-heap')
        put(pack/'probes/probe/ROOT', b'session PM_Probe = Semantic_Base +\n')
        put(pack/'probes/restore.ML', hot.probe_image.restore_ml((stage/'work/probe.ML').read_text()).encode())
        data = encode(dict(binding=hot.binding(stage, cp), files=hot.inventory(pack)))
        put(pack/'index.json', data)
        self.pack = pack.rename(self.cache/digest(data))

    def test_catalog_checks_bytes_and_separates_archive_from_cache(self):
        row, = hot.catalog(self.cache)['s']
        self.assertEqual(row['pack'], self.pack.name)
        self.assertEqual(row['probes'], {'probe': 2})
        self.assertEqual(row['targets'], 1)
        (self.pack/self.probe).write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            hot.catalog(self.cache)

    def test_cache_lookup_load_and_launch_isolation(self):
        with patch.object(hot, 'build') as build:
            self.assertEqual(hot.cached(self.stage, self.cp, self.cache), (self.pack,'hit'))
            build.assert_not_called()
        info = hot.install(self.stage, self.cp, self.pack)
        cmd, env = [], {}
        hot.attach(self.stage, self.cp, cmd, env)
        self.assertEqual(env['PM_HOT_PACK'], self.pack.name)
        self.assertEqual(cmd, ['--mount', f'type=bind,src={self.pack}/probes,dst=/pm-images,readonly'])
        image = self.stage/hot.hot_resident.HOME/'runs'/info['resident']['run']/'heap/test/PM_Warm'
        image.chmod(0o644)
        image.write_bytes(b'bad')
        with self.assertRaisesRegex(ValueError, 'Changed staged'):
            hot.attach(self.stage, self.cp, [], {})

    def test_receipt_stays_checkable_after_continuation(self):
        info = hot.install(self.stage, self.cp, self.pack)
        resident, lane = info['resident'], info['probes']['probe']
        actual = dict(lane, heap_sha256=lane['sha256'], priming_requests=0, passes=1)
        receipt = dict(heap=resident['run'], heap_sha256=resident['sha256'], rechecked=0, replay=None,
                       pinned=1, selection_hash=resident['selection_hash'], probes={'probe':actual})
        scope = dict(selected=1, selection_hash=receipt['selection_hash'])
        put(self.stage/hot.hot_resident.HOME/'selected.json', {'later': 'edit'})
        with self.assertRaises(ValueError):
            hot.attach(self.stage, self.cp, [], {})
        result = hot.verified_scope(self.stage, self.cp, scope, receipt)
        self.assertEqual(result['heaps'], {resident['run']: resident})
        actual['priming_requests'] = 1
        with self.assertRaisesRegex(ValueError, 'Probe did not restore'):
            hot.verified_scope(self.stage, self.cp, scope, receipt)
        put(self.stage/'parent-log/cutoff/selected.json', {})
        with self.assertRaisesRegex(ValueError, 'Changed Resident inputs'):
            hot.verified_scope(self.stage, self.cp, scope, receipt)

    def test_fail_before_import_on_damaged_pack(self):
        for name in ('index.json', self.probe, 'probes/restore.ML', 'resident/run/heap/test/PM_Warm'):
            path = self.pack/name
            data = path.read_bytes()
            path.chmod(0o644)
            path.write_bytes(data+b'x')
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'digest mismatch|SHA-256'):
                hot.install(self.stage, self.cp, self.pack)
            self.assertNotIn('internal_hot', self.cp)
            path.write_bytes(data)
        (self.pack/'linked').symlink_to(self.probe)
        with self.assertRaisesRegex(ValueError, 'Unsafe cache entry'):
            hot.verify(self.stage, self.cp, self.pack)

    def test_compatible_policy_change_but_not_ml_or_snapshot(self):
        cp = deepcopy(self.cp)
        cp['tools']['work/board.py'] = put(self.stage/'work/board.py', b'new scheduler')
        hot.verify(self.stage, cp, self.pack)
        with self.assertRaisesRegex(ValueError, 'snapshot'):
            hot.verify(self.stage, dict(cp, internal_snapshot='wrong'), self.pack)
        cp['tools']['work/probe.ML'] = put(self.stage/'work/probe.ML', b'new prover')
        with self.assertRaisesRegex(ValueError, 'checker'):
            hot.verify(self.stage, cp, self.pack)
        with patch.object(hot, 'build', return_value={'path': 'built-dir'}) as make:
            self.assertEqual(hot.cached(self.stage, cp, self.cache), (Path('built-dir'), 'built'))
            make.assert_called_once()

    def test_maker_has_no_mounted_credentials_or_campaign_writes(self):
        tmp = self.stage.parent/'scratch'
        for sub in ['work', 'pack', 'tools']:
            (tmp/sub).mkdir(parents=True)
        command = ['docker','run','--detach','--name','trial','--network','none','--mount',
                   'type=bind,src=/original,dst=/work','--mount','type=bind,src=/credentials,dst=/agent-home',
                   '--mount','type=bind,src=/assets,dst=/parent-heaps,readonly',
                   'image','bash','-ec','exec bash /task/launch.sh']
        args = hot.builder_command(command, tmp)
        self.assertIn('--rm', args)
        self.assertNotIn('--detach', args)
        self.assertNotIn('src=/original', str(args))
        self.assertNotIn('src=/credentials', str(args))
        self.assertIn('dst=/parent-heaps,readonly', str(args))
        self.assertIn('exec bash /hot-tools/launch.sh', args[-1])
        command[command.index('none')] = 'bridge'
        with self.assertRaises(ValueError):
            hot.builder_command(command, tmp)
