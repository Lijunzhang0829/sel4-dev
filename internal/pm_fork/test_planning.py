import copy
from pathlib import Path
import tempfile
import unittest

from . import planning
from .planning_handoff import advise, load
from .store import digest, encode


class PlanningTrial(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stage = Path(tmp.name).resolve()
        task = self.stage/'task'
        task.mkdir()
        home = self.stage/'work/state/refine'
        (home/'jobs').mkdir(parents=True)
        (home/'lock').touch()
        ids = ['c0001','c0002','c0003','c0004']
        self.board = dict(owners=dict.fromkeys(ids, 'main'), active_workers=['main'],
                          needs={'c0002':{'c0003':{}}, 'c0004':{'c0001':{}}})
        bench = dict(base_import='Semantic_Base.Semantic_Root', contracts=[
            dict(id=k, name='foo_'+k, context=[], statement='lemma foo_'+k+': "True"') for k in ids])
        (task/'benchmark.json').write_bytes(encode(bench))
        (task/'CONTINUE.txt').write_bytes(b'Original')
        (home/'board.json').write_bytes(encode(self.board))
        (home/'selected.json').write_bytes(encode({'c0001':dict(proof='not_for_planning')}))
        (home/'jobs/one.json').write_bytes(encode(dict(state='queued', inputs={'c0003':{}})))
        self.cp = dict(arm='proofmason', internal_engine='current', internal_snapshot='snapshot',
                       consumed_seconds=10, internal_state='state', internal_changes=[],
                       tools={planning.PROMPT:digest(b'Original')},benchmark_sha256=digest(encode(bench)),
                       board_sha256=digest(encode(self.board)),selection='selection',
                       selected_sha256=digest((home/'selected.json').read_bytes()))

    def test_pair(self):
        before = copy.deepcopy(self.cp)
        planning.install(self.stage,self.cp)
        planning.verify(self.stage,self.cp)
        self.assertEqual(len(planning.compare(before,self.cp)),3)
        path = self.stage/planning.PLAN
        self.assertNotIn('not_for_planning',path.read_text())
        packet = load(path)['initial']['main']
        self.assertEqual([r['id'] for r in packet['complete']],['c0004'])
        self.assertEqual([r['id'] for r in packet['explore']],['c0002'])
        self.assertEqual(load(self.stage/'work/state/refine/board.json'),self.board)
        self.cp['tools']['work/native.py']='changed'
        with self.assertRaises(ValueError):
            planning.compare(before,self.cp)
        path.write_text('{}')
        with self.assertRaisesRegex(ValueError,'changed'):
            planning.verify(self.stage,self.cp)

    def test_updated_dependencies(self):
        fresh = advise({},self.board,{'c0001','c0003'},set(),'main')
        self.assertEqual([r['id'] for r in fresh['complete']],['c0002','c0004'])
        self.assertFalse(fresh['explore'])
        with self.assertRaises(ValueError):
            advise({},self.board,set(),set(),'inactive')

    def test_exclusion(self):
        for override in [dict(arm='codex'),dict(internal_engine='frozen')]:
            with self.assertRaises(ValueError):
                planning.install(self.stage,dict(self.cp,**override))
        (self.stage/'task/verification-only').touch()
        with self.assertRaises(ValueError):
            planning.install(self.stage,self.cp)
        self.assertFalse((self.stage/planning.PLAN).exists())
