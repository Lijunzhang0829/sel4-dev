"""Recovery timing, immutable heap bindings, and diagnostic lane affinity."""
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock
from .prewarm import start

from .prewarm.start import progress, verify_receipt
from .tooling.vero.isabelle.campaign_log import recovery_index, verify_archive, sha
from .work import routing
from . import test_workflow as fixture

with patch.object(sys,'path',[str(Path(__file__).parent/'work'),*sys.path]):
    from .prewarm import load


class Recovery(unittest.TestCase):
    def test_gap_ancestors_evicted_before_archived_states(self):
        old = list(range(128))
        paths = {k:([k+1000,k] if k<23 else [k]) for k in old}
        cache = []
        for k in load.prefix_plan(old,paths):
            for item in ([k] if k in cache else paths[k]):
                if item in cache:
                    cache.remove(item)
                cache.insert(0,item)
                del cache[128:]
        self.assertEqual(set(cache),set(old))
        self.assertEqual(load.prefix_plan([3,2,1],{1:[1],2:[1,2],3:[1,2,3]}),[3])

    def test_clock(self):
        cp = dict(consumed_seconds=16116,budget_seconds=28800)
        row = progress(cp,2647.177)
        self.assertEqual((row['charged_seconds'],row['remaining_seconds']),(2648,10036))
        self.assertEqual(progress(cp,13000)['remaining_seconds'],0)
        self.assertEqual(progress(cp,13000)['charged_seconds'],12684)
        self.assertEqual(cp['consumed_seconds'],16116)

    def test_reject_incomplete_reconstruction(self):
        cp = dict(verified_targets=270,recovery=dict(heaps={'old':{}},probes={'probe':'x'}))
        record = dict(targets=270,pinned=215,rechecked=55,heap='old',replay='run',
                      resident='gen',selection_hash='hash',probes={'probe':{}})
        verify_receipt(cp,record)
        for diff in (dict(pinned=216),dict(probes={}),dict(heap='other'),dict(replay=None)):
            with self.assertRaises(ValueError):
                verify_receipt(cp,{**record,**diff})

    @patch.dict(os.environ,CAMPAIGN_SECONDS='100')
    def test_charge_before_handoff_and_stop_on_failure(self):
        for outcome in ('valid','invalid','late'):
            with self.subTest(outcome=outcome),tempfile.TemporaryDirectory() as name:
                log = Path(name)
                cp = dict(budget_seconds=100,consumed_seconds=90,invocations=1,
                          verified_targets=2,run_id='r',original_started_at='2026-01-01T00:00:00+00:00')
                (log/'resume.json').write_text(json.dumps(cp))
                child = Mock()
                child.poll.return_value = None
                child.stdout.readline.return_value = json.dumps(dict(targets=2,pinned=0,rechecked=2,
                    heap=None,replay='run',resident='generation',selection_hash='hash')).encode()
                if outcome=='invalid':
                    child.stdout.readline.return_value = b''
                clock = [50.]
                def select(*args):
                    clock[0] += 10 if outcome=='late' else 3.2
                    return [child.stdout],[],[]
                with patch.object(start.time,'monotonic',side_effect=lambda:clock[0]), \
                     patch.object(start.subprocess,'Popen',return_value=child), \
                     patch.object(start.select,'select',side_effect=select), \
                     patch.object(start.os,'execvp',side_effect=SystemExit) as launch:
                    expected = {'valid':SystemExit,'invalid':RuntimeError,'late':TimeoutError}
                    with self.assertRaises(expected[outcome]):
                        start.main(log)
                    self.assertEqual(launch.called,outcome=='valid')
                saved = json.loads((log/'resume.json').read_bytes())
                self.assertEqual(saved['consumed_seconds'],100 if outcome=='late' else 94)
                status = json.loads((log/'reconstruction.json').read_bytes())
                self.assertEqual(status['status'],'reconstruction_verified' if outcome=='valid'
                                 else 'reconstruction_failed')
                self.assertEqual(status['remaining_seconds'],100-saved['consumed_seconds'])

    def test_reconstruction_accounting_audit(self):
        with tempfile.TemporaryDirectory() as root:
            log = Path(root)
            recovery = dict(status='reconstruction_verified',receipt=dict(targets=270,pinned=215,rechecked=55),
                            selected_targets=270,consumed_before=16116,charged_seconds=100,remaining_seconds=12584)
            (log/'result.json').write_text(json.dumps(dict(consumed_seconds=16216,budget_seconds=28800,
                                                        recovery_charged_seconds=100)))
            for charged in (100,99):
                (log/'reconstruction.json').write_text(json.dumps(dict(recovery,charged_seconds=charged)))
                (log/'archive.json').write_text(json.dumps({p.name:sha(p) for p in log.glob('*.json')
                                                         if p.name!='archive.json'}))
                self.assertEqual('reconstruction' in verify_archive(log),charged==99)

    def test_image_binding_and_priority(self):
        with tempfile.TemporaryDirectory() as root:
            h = Path(root)
            inv = SimpleNamespace(runs=h/'runs')
            a,b = 'a'*32,'b'*32
            original = {'c0001':fixture.candidate(),'c0002':fixture.candidate('c0001')}
            for run,ids in [(a,['c0001']),(b,list(original))]:
                d = inv.runs/run
                (d/'heap/ml').mkdir(parents=True)
                (d/'heap/ml/PM_Warm').write_text('data')
                (d/'manifest.json').write_text(json.dumps(dict(inputs={k:original[k] for k in ids})))
                (d/'result.json').write_text(json.dumps(dict(operation='build',status='passed',ids=ids,run=run)))
                (d/'recovery.json').write_text('{}')
            cp = dict(recovery=recovery_index(h))
            self.assertEqual(load.candidates(inv,cp,original),[b,a])
            self.assertEqual(load.candidates(inv,cp,{**original,'c0001':fixture.candidate(proof='changed')}),[])
            (inv.runs/b/'recovery.json').write_text('{"source_sha256":"changed"}')
            self.assertEqual(load.candidates(inv,cp,original),[a])
            self.assertEqual(load.candidates(inv,{},original),[])

    @patch.dict(os.environ,PM_NATIVE_SLOTS='4',PM_RECOVERY_LANE='probe-2',PM_AGENT='reconstruction')
    def test_lane_affinity(self):
        root = Path('/fixture')
        self.assertEqual(routing.probe_dispatch(root,'1',[],False,True),(root/'probe-2',None))
        with self.assertRaises(ValueError):
            routing.probe_dispatch(root,'1',[],True,False)
        with patch.dict(os.environ,PM_RECOVERY_LANE='../invalid'):
            with self.assertRaises(ValueError):
                routing.probe_dispatch(root,'1',[],False,True)

    def test_stage_contains_recovery_launcher(self):
        fixture.Workflow.setUp(self)
        files = json.loads((self.stage/'manifest.json').read_bytes())
        self.assertIn('task/prewarm/start.py',files)
        self.assertIn('task/prewarm/load.py',files)
