from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import sys
import unittest

from regen.v5.work.head_order import feedback, observe, order
from .stage_head import REFERENCE, differences, stage


class ExploreTests(unittest.TestCase):
    def setUp(self):
        self.view = dict(event_type='planning_recommendation',agent_id='w',
                         recommendations=[['w','a','b']])
        self.hist = {}
        ids = 'abcdef'
        self.data = dict(owners=dict.fromkeys(ids,'w'),theory_of=dict(zip(ids,ids)),drafts={})
        self.graph = dict(policy='E',rotate='requested',exploration='spaced5',explore_after=3,
                          layers=dict(a=0,b=1,c=7,d=3,e=4,f=5),
                          statement_lengths=dict(a=10,b=5,c=20,d=200,e=40,f=8),
                          external=dict(a=['b'],b=[],c=['b','d','e','f'],d=[],e=['b'],f=[]))

    def rank(self,busy=()):
        rows=[dict(id=k,owner='w',waiting=[],ready=[],requested_by=['g'] if k=='a' else [])
              for k in self.data['owners']]
        return order(rows,self.data,{},set(busy),self.graph,self.hist)[0]

    def test_phases_preserve_completion_and_busy(self):
        for i,k in [(0,'b'),(4,'c'),(9,'d')]:
            self.hist={'roles':{'w':dict(explore_epoch=i)}}
            row=self.rank()
            self.assertEqual((row['id'],row['explore']),('a',k))
            self.assertLessEqual(len(row['explore_info']['missing_hint']),3)
            self.assertNotEqual(self.rank([k])['explore'],k)
        self.assertNotIn('explore',self.rank('bcdef'))

    def test_progress_not_polling(self):
        def emit(event):
            observe(self.hist,event,explore_after=3)
        for _ in range(25):
            emit(self.view)
        emit(dict(event_type='job_submitted',agent_id='other',target_ids=['e']))
        for k in 'cccd':
            emit(self.view)
            emit(dict(event_type='probe_queued',agent_id='w',logical_target=k))
        role=self.hist['roles']['w']
        self.assertEqual(role['explore_steps'],2)
        emit(self.view)
        emit(dict(event_type='job_submitted',agent_id='w',target_ids=['e','f']))
        self.assertEqual(role['explore_epoch'],1)
        self.assertNotEqual(self.rank()['explore'],'b')
        emit(dict(event_type='board_need',ids=['e'],provider='b'))
        self.assertNotIn('b',role['explore_visits'])

    def test_restart_and_cache(self):
        with TemporaryDirectory() as d:
            path=Path(d)/'events'
            cache=Path(d)/'cache'
            def read(n):
                return feedback(path,cache,lambda p,v:p.write_text(json.dumps(v)),n)
            path.write_text(json.dumps(self.view)+'\n')
            read(0)
            read(3)
            with path.open('a') as f:
                print(json.dumps(dict(event_type='probe_queued',logical_target='b',agent_id='w')),file=f)
            self.assertEqual(read(3)['roles']['w']['explore_epoch'],1)
            self.assertEqual(read(3)['roles']['w']['explore_epoch'],1)
            self.assertNotIn('explore_epoch',read(0)['roles']['w'])

    @unittest.skipUnless(REFERENCE.exists(),'requires pm-cost archive')
    def test_frozen_interfaces(self):
        for policy in ('E_feedback_explore','E_feedback_p0','E_feedback_open'):
            with self.subTest(policy=policy), TemporaryDirectory() as d:
                self.check_interfaces(d,policy)

    def check_interfaces(self,d,policy):
        root=Path(d)/'dry'
        stage(REFERENCE,root,policy,seconds=1800)
        self.assertEqual(differences(REFERENCE,root,seconds=1800),[])
        subprocess.run([sys.executable,'-B','-c',"""
import board,json,contextlib
from pathlib import Path
from types import SimpleNamespace
task=Path('../task')
contracts=json.loads((task/'benchmark.json').read_bytes())['contracts']
theories=json.loads((task/'theory-plan.json').read_bytes())['theories']
groups={k:g['name'] for g in theories for k in g['contract_ids']}
home=Path('state/refine')
home.mkdir()
inv=SimpleNamespace(home=home,scope='refine',contract={c['id']:c for c in contracts}.__getitem__,
                    lock=contextlib.nullcontext,selected=dict)
b=board.Board(inv)
b.head=json.loads((task/'head-order.json').read_bytes())
assert b.head['rotate']=='requested' and b.head['explore_after']==3
data=dict(owners=dict.fromkeys(groups,'w'),theory_of=groups,drafts={},needs={},
          events=[dict(workers=['w'],seq=1,worker='w',action='plan',ids=[])])
board.assistance.snapshot=lambda obj:(data,{})
board.assistance.handoff=lambda *args:{}
b.find=lambda *args,**kwargs:[]
b.read=lambda:data
rows=b.tasks('w')
brief=b.brief('w',None)
handoff=b.handoff('w')
for op,answer in [('tasks',rows),('brief',brief),('handoff',handoff)]:
    b.record_order(op,'w',answer)
logs=list(map(json.loads,Path('state/timeline.jsonl').open()))
records=[e for e in logs if e['event_type']=='planning_recommendation']
assert len(records)==3
for e in records:
    assert e['recommendations']==[['w',rows[0]['id'],rows[0]['explore']]]
    if b.head.get('respond'):
        assert e['plan_info'][rows[0]['id']]['last_need']==0
    if b.head.get('opening'):
        assert e['plan_info'][rows[0]['id']]['batch']==[r['id'] for r in rows[:4]]
    assert e['explore_info'][rows[0]['explore']]['reason']=='provider'
"""],cwd=root/'work',check=True)
