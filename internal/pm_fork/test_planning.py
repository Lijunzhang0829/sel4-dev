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
        self.cp = dict(arm='proofmason', native_slots=4, internal_engine='current', internal_snapshot='snapshot',
                       consumed_seconds=10, internal_state='state', internal_changes=[],
                       tools={planning.PROMPT:digest(b'Original')},benchmark_sha256=digest(encode(bench)),
                       board_sha256=digest(encode(self.board)),selection='selection',
                       selected_sha256=digest((home/'selected.json').read_bytes()))

    def test_mismatched_slots(self):
        for n in (3,5):
            with self.assertRaisesRegex(ValueError, '4 Isabelle'):
                planning.install(self.stage,dict(self.cp,native_slots=n))
            with self.assertRaisesRegex(ValueError, '4 Isabelle'):
                planning.verify(self.stage,dict(self.cp,native_slots=n,internal_route='auto-v4'))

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


class ProgressiveTrial(unittest.TestCase):
    def setUp(self):
        self.rows = [dict(id=k,name=k,context=[]) for k in 'abcdefghij']
        self.board = dict(owners=dict.fromkeys('abcdefghij','main'),active_workers=['main','peer'],
                          needs={'c':{'a'}, 'd':{'b','i'}, 'e':{'f'},'g':{'a','h'}})
        self.groups = dict(a='A',b='A',h='B',i='B')

    def test_tentative_placement(self):
        from .planning_handoff import expand
        def place():
            return expand(self.groups,self.rows,self.board['needs'],{'a'})
        mapping = place()
        self.assertEqual(mapping['c'],'A')
        self.assertNotIn('d',mapping)
        self.assertNotIn('g',mapping)
        self.assertEqual(mapping['e'],mapping['f'])
        del self.board['needs']['c']
        self.rows[4]['context']=['different']
        self.assertEqual(place(),self.groups)
        self.assertEqual(len(self.groups),4)

    def test_capacity_and_conflicts(self):
        from .planning_handoff import expand
        self.rows[2]['name']='a'
        self.assertNotIn('c',expand(self.groups,self.rows,self.board['needs'],set()))
        self.rows[2]['name']='c'
        self.assertNotIn('c',expand(self.groups,self.rows,self.board['needs'],set(),2))

    def test_queues(self):
        from .planning_handoff import progressive
        self.board['owners']['b']='peer'
        def recommend(**kw):
            return progressive(self.groups,self.board,{'a'},{'f'},'main',contracts=self.rows,**kw)
        result = recommend()
        self.assertEqual(result,recommend())
        complete,explore = (result[k] for k in ('complete','explore'))
        self.assertGreater(len(complete),1)
        self.assertFalse(any(r['missing'] for r in complete))
        self.assertEqual(recommend(pressure=True),result)
        ids = [r['id'] for r in complete+explore]
        self.assertEqual(len(ids),len(set(ids)))
        self.assertFalse(set(ids)&set('abf'))
        self.assertIn('d',[r['id'] for r in explore])
        self.assertEqual(len({r['group'] or r['id'] for r in explore}),len(explore))

    def test_probe_feedback(self):
        from .planning_handoff import observations, progressive
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)/'refine'
            home.mkdir()
            path = home.parent/'timeline.jsonl'
            event = dict(event_type='probe_finished',logical_target='c',status='error',utc_ns=42)
            path.write_bytes((encode(event).strip()+b'\n')*3)
            signals = observations(home,self.board,{'a'},'main')
            self.assertEqual(signals['c']['failures'],3)
            self.assertEqual(signals,observations(home,self.board,{'a'},'main'))
            def top(signals):
                return progressive(self.groups,self.board,{'a'},{'b','f','h','i'},'main',1,
                                   contracts=self.rows,signals=signals)['complete'][0]['id']
            self.assertEqual(top({}),'c')
            self.assertNotEqual(top(signals),'c')
            self.board['needs']['c'].add('b')
            self.assertFalse(observations(home,self.board,{'a'},'main')['c']['failures'])
            self.assertTrue(observations(home,self.board,{'a'},'main','c','blocked')['c']['skip'])
            self.assertNotIn('skip',observations(home,self.board,{'a','b'},'main')['c'])

    def test_verified_unseeded_provider(self):
        from .planning_handoff import expand
        groups = expand({},self.rows,{'c':['a']},{'a'})
        self.assertEqual(groups['c'],groups['a'])

    def test_follow(self):
        from .planning_outcome import follow
        row = dict(worker='w',utc_ns=20,pressure=True,complete=[dict(id='x')],explore=[dict(id='y')])
        actions = [(10,'w','x'),(30,'z','x'),(25,'w','y'),(27,'w','y')]
        result = follow([row,row],actions,{'x','y'})
        self.assertEqual(result['calls'],{'w':2})
        self.assertEqual(result['complete']['later'],0)
        self.assertEqual(result['explore']['later_accepted'],['y'])

    def test_logical_target(self):
        from .planning_outcome import action_ids
        probe = dict(event_type='probe_started',target_ids=['context'])
        self.assertEqual(action_ids(probe),['context'])
        self.assertEqual(action_ids(dict(probe,logical_target='goal')),['goal'])
        self.assertEqual(action_ids(dict(probe,logical_target=None)),[])
        self.assertEqual(action_ids(dict(probe,event_type='job_submitted')),['context'])

    def test_refresh(self):
        from .planning_outcome import refresh_stats
        row = dict(worker='w',utc_ns=20,pressure=True,complete=[dict(id='x',group='A')],explore=[])
        rows = [row,dict(row,worker='z'),row,dict(row,pressure=False),
                dict(row,complete=[dict(id='x',group='B')])]
        stats = refresh_stats(rows,{'x':'A'})
        self.assertEqual(stats['repeats'],1)
        self.assertEqual(stats['regrouped'],['x'])
        self.assertGreater(stats['avoidable_bytes'],0)

    def test_dynamic_merge_would_close_long_cycle(self):
        from .planning_handoff import expand
        audit = []
        # a and b seeded. Joining c to them would contract c -> d -> e -> a.
        result = expand({'a':'G','b':'G'},self.rows,{'c':{'b','d'}},{'b','d','e','a'},
                        imports={'d':['e'],'e':['a']},audit=audit)
        self.assertNotIn('c',result)
        self.assertEqual(audit[0]['rejected'],{'c':'G'})
        self.assertEqual(len(audit[0]['group_cycle']),4)
