"""Exercise the installed prewarm logic offline, without starting Isabelle."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from regen.v5.work import pmtrace, routing
from . import hot_overlay, recorded
from .store import digest


class OverlayTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stage = Path(tmp.name).resolve()
        src = Path(pmtrace.__file__).resolve().parents[1]
        self.files = {}
        for name in ('work/probe-server', 'task/prewarm/start.py', 'task/prewarm/load.py'):
            target = self.stage/name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src/name.removeprefix('task/'), target)
            self.files[name] = digest(target.read_bytes())
        self.resident = dict(run='run', targets=1, sha256='heap', selection_hash='selection')
        self.keys = [pmtrace.fingerprint(['0',[s+'\n']]) for s in ('a','b')]
        self.image = dict(sha256='image', count=2, keys_sha256=pmtrace.fingerprint(self.keys))
        self.cp = dict(tools=dict(self.files), internal_changes=[], verified_targets=1,
                       recovery=dict(heaps={'run':{}}, probes={'probe':'hash'}),
                       internal_hot=dict(pack='pack', resident=self.resident, probes={'probe':self.image}))

    def loader(self):
        hot_overlay.install(self.stage,self.cp)
        ns = {'__name__':'test'}
        # Use the real routing.generation and fingerprint functions.
        native = SimpleNamespace(Inventory=None, libraries=None, tr=pmtrace)
        with patch.object(sys,'path',sys.path.copy()), patch.dict(sys.modules,
                native=native, manager=Mock(), health=Mock(), routing=routing):
            exec((self.stage/'task/prewarm/load.py').read_text(),ns)
        ns['STATE'] = self.stage/'work/state'
        ns['sp'] = Mock(PIPE=subprocess.PIPE)
        return ns

    def test_installs_idempotently_and_reverses_after_recapture(self):
        hot_overlay.install(self.stage,self.cp)
        hot_overlay.install(self.stage,self.cp)
        self.assertCountEqual(self.cp['internal_changes'],self.files)
        self.assertEqual(hot_overlay.originals(self.stage,self.cp),self.files)
        subprocess.run(['bash','-n',self.stage/'work/probe-server'],check=True)
        del self.cp['internal_hot']
        self.assertEqual(hot_overlay.originals(self.stage,self.cp),self.files)

    def test_reject_changed_tool_and_partial_overlay(self):
        hot_overlay.install(self.stage,self.cp)
        name = 'task/prewarm/load.py'
        path = self.stage/name
        path.write_text(path.read_text().replace('hot-verified','other'))
        with self.assertRaisesRegex(ValueError,'Changed hot tool'):
            hot_overlay.originals(self.stage,self.cp)
        self.cp['tools'][name] = digest(path.read_bytes())
        with self.assertRaisesRegex(ValueError,'Unsupported hot overlay'):
            hot_overlay.install(self.stage,self.cp)

    def test_live_probe_restart_uses_normal_parent(self):
        hot_overlay.install(self.stage,self.cp)
        work = self.stage/'work'
        (work/'probe.ML').write_text('original')
        fake = self.stage/'isabelle'
        fake.write_text('#!/bin/sh\necho "$@"\n')
        fake.chmod(0o755)
        env = dict(PATH=f'{self.stage}:{os.defpath}', PM_HOT_PACK='pack', PM_AGENT='checker-manager')
        subprocess.run(['bash',work/'probe-server'],env=env,check=True)
        command = (work/'state/probe/server.log').read_text()
        self.assertIn('-l Semantic_Base',command)
        self.assertIn('-e original',command)
        self.assertNotIn('/pm-images',command)

    def test_only_hot_candidate_and_no_cold_fallback(self):
        ns = self.loader()
        ns['candidates'] = lambda *args:['other','run']
        failed = Mock()
        failed.poll.return_value = 1
        ns['children'].append(failed)
        ns['spawn'] = Mock(return_value=failed)
        with self.assertRaises(RuntimeError):
            ns['start_resident'](None,self.cp,{'a':{}})
        ns['spawn'].assert_called_once_with('serve','--checkpoint','run')
        ns['candidates'] = lambda *args:['other']
        with self.assertRaisesRegex(RuntimeError,'Invalid hot Resident'):
            ns['start_resident'](None,self.cp,{'a':{}})
        ns['spawn'].assert_called_once()

    def test_verified_receipt_and_recorded_scope(self):
        plan = dict(versions={'a':'1'}, checkpoint=None, pinned={})
        summary = dict(residents={'service.json':plan}, versions=plan['versions'], heaps={})
        cp = self.cp
        cp['internal_resident'] = recorded.install(self.stage,cp['tools'],cp['internal_changes'],
                                                   summary,{'a':{'imports':[]}})
        cp['internal_resident']['checkpoint'] = 'run'
        self.resident['selection_hash'] = cp['internal_resident']['selection_hash']
        cp['verified_targets'] = 2
        original = dict(cp['tools'])
        hot_overlay.install(self.stage,cp)
        self.assertEqual(hot_overlay.originals(self.stage,cp),original)
        ns = {'__name__':'test'}
        exec((self.stage/'task/prewarm/start.py').read_text(),ns)
        lane = dict(count=2,generation='new',heap_sha256='image',keys_sha256=self.image['keys_sha256'],
                    priming_requests=0,passes=1)
        receipt = dict(targets=1,libraries=0,selection_hash=self.resident['selection_hash'],
                       resident='worker',heap='run',heap_sha256='heap',pinned=1,rechecked=0,
                       replay=None,probes={'probe':lane})
        ns['verify_receipt'](cp,receipt)
        self.assertEqual(receipt['selected_total'],2)
        for change in (dict(pinned=0),dict(rechecked=1),dict(replay='run'),dict(heap_sha256='bad'),
                       dict(probes={}),dict(probes={'probe':dict(lane,priming_requests=1)}),
                       dict(probes={'probe':dict(lane,heap_sha256='bad')})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                ns['verify_receipt'](cp,dict(receipt,**change))

    def prefix_test(self, result='hit'):
        ns = self.loader()
        lane = ns['STATE']/'probe'
        lane.mkdir(parents=True)
        (lane/'generation').write_text('new\n')
        (lane/'server.log').write_text('PROBE_HEAP_LOADED 2\nPROBE_READY\n')
        (lane/'prefixes.json.previous.1').write_text(json.dumps(dict(generation='old',keys=self.keys)))
        for letter in ('a','b'):
            (lane/letter).mkdir()
            (lane/letter/'input').write_text('0'*32+'W0'+letter+'\n'+chr(1)+'irrelevant')
        order = []

        def request(args, **kwargs):
            self.assertEqual(kwargs['input'],'\n')
            letter = Path(args[-1]).read_text()
            order.append(letter)
            marker = f'PROBE_PREFIX {letter} 1 hit\n'
            if result=='timeout':
                marker += 'PROBE_ERROR Timeout\n'
            if result=='miss':
                marker = f'PROBE_PREFIX {letter} 1 miss\nPROBE_STORED {letter} 1\n'
            if result=='rotated':
                (lane/'generation').write_text('replacement')
            (lane/letter/'diagnostic.log').write_text(marker)
            (lane/'prefixes.json').write_text(json.dumps(dict(generation='new',keys=self.keys)))
            return SimpleNamespace(stdout=letter,returncode=int(result=='timeout'))

        ns['prefix_plan'] = Mock(side_effect=AssertionError('Unexpected priming'))
        ns['sp'].run.side_effect = request
        verify = lambda: ns['restore_prefixes']('probe',1,self.image)
        return verify, order, lane/'hot-verified'

    def test_single_reverse_sweep(self):
        verify, order, marker = self.prefix_test()
        receipt = verify()
        self.assertEqual(order,['b','a'])
        self.assertEqual(marker.read_text(),'new')
        self.assertEqual(receipt['heap_sha256'],'image')
        self.assertEqual((receipt['passes'],receipt['priming_requests']),(1,0))

    def test_empty_image_needs_no_request(self):
        verify, order, marker = self.prefix_test()
        (marker.parent/'prefixes.json.previous.1').write_text('{"keys":[]}')
        (marker.parent/'server.log').write_text('PROBE_HEAP_LOADED 0\nPROBE_READY\n')
        self.image.update(count=0,keys_sha256=pmtrace.fingerprint([]))
        self.assertEqual(verify()['count'],0)
        self.assertEqual(order,[])
        self.assertEqual(marker.read_text(),'new')

    def test_no_retry_or_materialization(self):
        for result in ('miss','timeout','rotated'):
            with self.subTest(result=result):
                verify, order, marker = self.prefix_test(result)
                with self.assertRaises(RuntimeError):
                    verify()
                self.assertFalse(marker.exists())
                self.assertEqual(order,['b'])
                shutil.rmtree(marker.parent)
