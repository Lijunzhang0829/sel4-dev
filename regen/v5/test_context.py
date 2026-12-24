import fcntl
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import test_workflow as fixture
from .tooling.vero.isabelle import campaign_log
from .work import native, routing, health
from .replay_context import simulate


class Library(unittest.TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm
    batch = fixture.Workflow.batch
    commit = fixture.Workflow.commit

    def test_library_identity_and_invalidation(self):
        self.commit({'c0001':fixture.candidate()})
        text = self.work/'helper'
        text.write_text('lemma shared_demo: "True" by simp')
        lib = json.loads(self.pm('library',text,'--dep','c0001'))
        entry = dict(fixture.candidate('c0001'), libraries=[lib])
        self.commit({'c0002':entry})
        name = native.library_name(lib)
        self.assertEqual(json.loads(self.pm('get-library',name)), lib)
        self.assertIn(name,self.pm('find','shared_demo'))
        self.commit({'c0003':entry})
        self.pm('build')
        repo = self.home/'built'
        self.assertEqual(len(list(repo.glob('Library_*.thy'))),1)
        self.assertNotIn('Goal_c0002',(repo/'Goal_c0003.thy').read_text())
        with self.assertRaises(ValueError):
            native.libraries(dict(fixture.candidate(),libraries=[lib]))
        self.pm('accept',self.batch({'c0001':fixture.candidate(proof='by auto')}),'--replace')
        self.assertFalse(repo.is_symlink())
        self.pm('get-library',name,fail=True)

    def test_minimize_keeps_selection(self):
        self.commit({"c0001":fixture.candidate(),"c0002":fixture.candidate("c0001")})
        selection = (self.home/"selected.json").read_bytes()
        result = json.loads(self.pm("minimize","c0002"))
        self.assertEqual(result["proposed"],[])
        self.assertEqual((self.home/"selected.json").read_bytes(),selection)
        self.pm("accept",result["checked_run"],"--replace")
        self.assertEqual(json.loads((self.home/"selected.json").read_bytes())["c0002"]["imports"],[])

    def test_bad_library(self):
        for body in ['lemma bad: "True" sorry','lemma x [simp]: "True" by simp']:
            with self.assertRaises(ValueError):
                native.library_name(dict(aux=body,imports=[],arch=False))

    def test_checkpoint_stale(self):
        self.commit({'c0001':fixture.candidate()})
        with patch.object(native,'ROOT',self.work), patch.object(native,'platform_id',return_value='arch'), patch.object(native,'parent_identity',return_value='test'):
            inv = native.Inventory(True)
            path = inv.runs/('b'*32)
            folder = path/'heap/arch'
            folder.mkdir(parents=True)
            (folder/'PM_Warm').write_text('data')
            (folder.parent/'ROOT').write_text('session PM_Warm = Semantic_Base +\n')
            files,_ = inv.sources(inv.selected(),['c0001'])
            native.atomic(path/'result.json',dict(operation='checkpoint',status='passed',run=path.name,
                benchmark_id=inv.spec['benchmark_id'],roots=['c0001'],returncode=0,
                source_sha256=native.digest(native.encode(native.file_hashes(files))),
                heap_sha256=native.sha_file(folder/'PM_Warm'),parent_identity='test'))
            self.assertIn('c0001',native.checkpoint(inv,path.name)[1])
            (folder/'PM_Warm').write_text('broken')
            with self.assertRaises(ValueError):
                native.checkpoint(inv,path.name)
            (folder/'PM_Warm').write_text('data')
            self.pm('accept',self.batch({'c0001':fixture.candidate(proof='by auto')}),'--replace')
            with self.assertRaises(ValueError):
                native.checkpoint(inv,path.name)


class Pool(unittest.TestCase):
    def test_multiple_lanes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,PM_NATIVE_SLOTS='6'):
            home = Path(tmp)
            for i in [1,5]:
                ep = routing.endpoint(home,i)
                d = home/str(i)
                d.mkdir()
                native.atomic(ep,dict(lane=i,path=str(d)))
                guard = ep.with_suffix('.lock').open('a')
                self.addCleanup(guard.close)
                fcntl.flock(guard,fcntl.LOCK_EX)
            native.atomic(home/'5/cost.json',dict(versions={'a':'v'}))
            with patch.object(routing.tr,'emit'):
                with routing.route(home,{'a':'v','b':'x'},['b'],1) as warm:
                    self.assertEqual(warm[1]['lane'],5)
                    with routing.route(home,{'b':'x'},['b'],1) as free:
                        self.assertEqual(free[1]['lane'],1)
            with self.assertRaises(ValueError):
                routing.endpoint(home,7)

    def test_diamond_and_failed_target(self):
        deps = dict(a=[],b=['a'],c=['a'],d=['b','c'],e=[])
        entries = {k:fixture.candidate(*v) for k,v in deps.items()}
        original = routing.versions(entries,entries)
        state = dict(versions=dict(original),parents=deps.copy())
        routing.update(state,original,['d'],deps,[],False)
        self.assertEqual(set(state['versions']),set('abce'))
        entries['a']['proof']='by auto'
        versions = routing.versions(entries,entries)
        self.assertNotEqual(original['d'],versions['d'])
        routing.update(state,{'a':versions['a']},['a'],{'a':[]},[],True)
        self.assertEqual(set(state['versions']),set('ae'))

    def test_n_slots(self):
        events = [dict(event_type='gate_acquired',event_id='z',gate_id='g',
                       campaign_id='demo',slot=6,native_slots=6)]
        self.assertNotIn('slot_conflict',campaign_log.audit_timeline(events,{},'demo',6)['issues'])
        self.assertIn('slot_conflict',campaign_log.audit_timeline(events,{},'demo',2)['issues'])
        with patch.dict(os.environ,PM_NATIVE_SLOTS='0'):
            with self.assertRaises(ValueError):
                health.capacity()

    def test_probe_prefers_free_then_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            for name in ('probe','probe-2'):
                d=p/name
                d.mkdir()
                guard=(d/'server.lock').open('a')
                self.addCleanup(guard.close)
                fcntl.flock(guard,fcntl.LOCK_EX)
                (d/'generation').write_text('g')
            native.atomic(d/'prefixes.json',dict(generation='g',keys=[routing.tr.fingerprint(['1',['foo']])]))
            self.assertEqual(routing.probe_lane(p,'1',['foo'],False),d)
            with (d/'lock').open('a') as guard:
                fcntl.flock(guard,fcntl.LOCK_EX)
                self.assertEqual(routing.probe_lane(p,'1',['foo'],False),p/'probe')

    def test_longest_prefix_beats_multiple_shorter_hits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parts = ["a", "b", "c"]
            for name, depths in [("probe", [1, 2]), ("probe-2", [3])]:
                lane = root / name
                lane.mkdir()
                (lane/"generation").write_text("g")
                native.atomic(lane/"prefixes.json", dict(generation="g", keys=[
                    routing.tr.fingerprint(["1",parts[:n]]) for n in depths]))
            with patch.object(health, "live_probe", return_value=True):
                self.assertEqual(routing.probe_lane(root,"1",parts,False),root/"probe-2")
                (root/"probe-2/generation").write_text("restarted")
                self.assertEqual(routing.probe_lane(root,"1",parts,False),root/"probe")

    def test_trace(self):
        row = dict(versions={'a':'v','b':'1'},roots=['b'],imports={'a':[],'b':['a']},run='test',
                   passed=True,seconds={})
        self.assertEqual(simulate([row,row],1,'finish')['loads'],1)
        self.assertEqual(simulate([row,row],1,'cold')['loads'],2)
