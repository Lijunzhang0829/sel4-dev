import json
from pathlib import Path
import shutil
import tempfile
import unittest
import zlib

from regen.v5 import restore
from . import recorded, snapshot, store
from .launch import verify_inputs


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root/'vault'
        self.work = self.root/'work'
        self.work.mkdir()
        self.file = self.work/'sample'
        self.file.write_bytes(b'x'*(1<<20)+b'end')

    def save(self, db, **fields):
        return store.put(db,snapshot.tree(self.work,'work'),fields)

    def test_legacy_policies_only_in_frozen_branch(self):
        config = dict(step_cache="1", knowledge_demand="on", repository_ranking="on")
        self.assertEqual(snapshot.scheduling(config,"current"), {"step_cache":"1"})
        self.assertEqual(snapshot.scheduling(config,"frozen"), config)

    def test_repeat_dedup_and_mutation_isolation(self):
        with store.store(self.db,write=True) as db:
            first = self.save(db)
            self.assertEqual(first['new_blocks'],2)
            again = self.save(db)
            self.assertEqual(again['new_blocks'],0)
            self.assertEqual(first['snapshot'],again['snapshot'])
            self.file.write_bytes(self.file.read_bytes()+b'2')
            self.assertEqual(self.save(db)['new_blocks'],1)
        with store.store(self.db) as db:
            for name in ('branch1','branch2'):
                branch = self.root/name
                branch.mkdir()
                store.materialize(db,store.read(db,first['snapshot']),branch)
        (self.root/'branch1/work/sample').write_text('edited')
        self.assertTrue((self.root/'branch2/work/sample').read_bytes().endswith(b'end'))
        self.assertTrue(self.file.read_bytes().endswith(b'end2'))

    def test_rollback_and_corruption(self):
        with self.assertRaisesRegex(ValueError,'interrupt'):
            with store.store(self.db,write=True) as db:
                self.save(db)
                raise ValueError('interrupt')
        with store.store(self.db,write=True) as db:
            self.assertEqual(list(store.entries(db)),[])
            snap = self.save(db)
            db.execute('UPDATE objects SET body=?',(zlib.compress(b'other'),))
            branch = self.root/'branch'
            branch.mkdir()
            with self.assertRaisesRegex(ValueError,'Corrupt'):
                store.materialize(db,store.read(db,snap['snapshot']),branch)

    def test_point_and_lineage(self):
        with store.store(self.db,write=True) as db:
            parent = self.save(db,run='run',parent=None,active_seconds=5)['snapshot']
            child = self.save(db,run='run',parent=parent,active_seconds=10)['snapshot']
            self.assertEqual(snapshot.lookup(db,'run',10),child)
            self.assertEqual(snapshot.lookup(db,'run',9,previous=True),parent)
            with self.assertRaisesRegex(ValueError,'No exact'):
                snapshot.lookup(db,'run',9)
            with self.assertRaisesRegex(ValueError,'No checkpoint'):
                snapshot.lookup(db,'run',4,previous=True)
            self.save(db,run='run',parent=parent,active_seconds=10,engine='other')
            with self.assertRaisesRegex(ValueError,'Ambiguous'):
                snapshot.lookup(db,'run',10)
            self.assertEqual(snapshot.lookup(db,'run',10,tip=child),child)

    def test_absolute_clock(self):
        from .__main__ import timestamp
        with store.store(self.db,write=True) as db:
            key = self.save(db,run='run',parent=None,active_seconds=16,
                            finished_at='2026-12-28T10:00:00+00:00')['snapshot']
            self.assertEqual(snapshot.lookup(db,'run',timestamp('2026-12-28T05:00:00-05:00')),key)
            with self.assertRaisesRegex(ValueError,'No checkpoint'):
                snapshot.lookup(db,'run',timestamp('2026-12-28T09:59:59Z'),previous=True)

    def test_home_exclusions_and_link_rejection(self):
        for folder in ('task','tooling','log/metrics','home/.codex/sessions'):
            (self.root/folder).mkdir(parents=True)
        home = self.root/'home'
        for name in ('auth.json','config.toml','sessions/thread.jsonl','state_5.sqlite','state_5.sqlite-wal',
                     'shell_snapshots/personal','skills/private'):
            f = home/'.codex'/name
            f.parent.mkdir(exist_ok=True)
            f.touch()
        files = [p.name for k,p in snapshot.source_paths(self.root,home) if k.startswith('agent-home/')]
        self.assertEqual(sorted(files),['sessions','state_5.sqlite','state_5.sqlite-wal','thread.jsonl'])
        (self.work/'link').symlink_to(home)
        with self.assertRaisesRegex(ValueError,'Nonportable'):
            list(snapshot.tree(self.work,'work'))

    def test_original_engine_boundary(self):
        from regen.v5.__main__ import prepare
        task = self.root/'benchmark.json'
        task.write_text(json.dumps({'contracts':[dict(id='c0001',name='x',statement='lemma x: True',context=[])]}))
        stage = self.root/'stage'
        prepare(task,stage)
        self.assertFalse(any('pm_fork' in str(p) for p in stage.rglob('*')))
        self.assertFalse(any((stage/'work/state/probe').iterdir()))
        self.assertFalse(any(b'internal.pm_fork' in p.read_bytes() for p in stage.rglob('*') if p.is_file()))

    def test_reject_changed_session_or_job(self):
        stage = self.root
        (stage/'work/state/refine/jobs').mkdir(parents=True)
        cp = {'internal_state':store.digest(store.encode({}))}
        (stage/'work/state/refine/jobs/j.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'queued job'):
            verify_inputs(stage,cp,{})


class RecordedTest(unittest.TestCase):
    def setUp(self):
        self.selected = {'a':dict(imports=[]),'b':dict(imports=['a'])}
        self.lane = dict(versions={'a':'1'},checkpoint=None,pinned={})
        self.summary = dict(residents={'service.json':self.lane},versions={'a':'1','b':'2'},heaps={})

    def test_reject_stale_and_unclosed(self):
        self.lane['versions'] = {'a':'stale'}
        with self.assertRaisesRegex(ValueError,'Stale'):
            recorded.scope(self.summary,self.selected)
        self.lane['versions'] = {'b':'2'}
        with self.assertRaisesRegex(ValueError,'closed'):
            recorded.scope(self.summary,self.selected)

    def test_receipt_checks_actual_coverage_and_unchanged_total(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp).resolve()
            src = Path(restore.__file__).parent/'prewarm'
            shutil.copytree(src,stage/'task/prewarm')
            files, changed = {}, []
            plan = recorded.install(stage,files,changed,self.summary,self.selected)
            self.assertEqual(plan,recorded.install(stage,files,changed,self.summary,self.selected))
            self.assertEqual(len(changed),2)
            script = stage/'task/prewarm/start.py'
            ns = {'__name__':'test'}
            exec(compile(script.read_bytes(),str(script),'exec'),ns)
            cp = dict(verified_targets=2,internal_resident=plan)
            receipt = dict(targets=1,libraries=0,rechecked=1,pinned=0,replay='run',heap=None,
                           resident='worker',selection_hash=plan['selection_hash'])
            ns['verify_receipt'](cp,receipt)
            self.assertEqual(receipt['selected_total'],2)
            self.assertEqual(cp['verified_targets'],2)
            with self.assertRaisesRegex(ValueError,'Coverage'):
                ns['verify_receipt'](cp,dict(receipt,targets=2))
            with self.assertRaisesRegex(ValueError,'closure'):
                ns['verify_receipt'](cp,dict(receipt,selection_hash='stale'))
