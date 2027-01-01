import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from regen.v5.work.head_order import observe, order
from regen.v5.task.capacity import resolve
from .stage_head import REFERENCE, differences, read, stage


class ActivityTest(unittest.TestCase):
    def setUp(self):
        self.state = {}
        self.view = dict(agent_id='w',event_type='planning_recommendation',
                         recommendations=[['w','a','b']])

    def work(self, *targets):
        observe(self.state,self.view)
        observe(self.state,dict(agent_id='w',event_type='job_submitted',target_ids=targets))

    def test_refresh_is_not_rejection(self):
        for _ in range(100):
            observe(self.state,self.view)
        self.work('b','c')
        self.work('b','c')
        self.assertFalse(self.state['roles']['w']['held'])
        self.work('d')
        self.assertEqual(self.state['roles']['w']['held'],{'a':[]})
        self.work('e','f','g','h')
        self.assertFalse(self.state['roles']['w']['held'])

    def test_new_demand_and_attempt_reset(self):
        for event in (dict(event_type='board_need',ids=['z'],provider='a'),
                      dict(event_type='probe_queued',agent_id='w',logical_target='a'),
                      dict(event_type='board_share',ids=['a']),
                      dict(event_type='board_assign',ids=['a'])):
            self.work('b')
            self.work('c')
            self.assertIn('a',self.state['roles']['w']['held'])
            observe(self.state,event)
            self.assertNotIn('a',self.state['roles']['w']['held'])

    def test_protect_and_surface(self):
        self.work('b')
        self.work('c')
        graph = dict(policy='E',rotate='requested',external=dict(a=[],b=[]),layers=dict(a=0,b=0))
        def rank(drafts=(),busy=(),waiting=False):
            rows = [dict(id=k,owner='w',ready=[],requested_by=['z'] if k=='a' else [],
                         waiting=['c'] if k=='b' and waiting else []) for k in 'ab']
            data = dict(owners={'a':'w','b':'w'},theory_of=dict(a='a',b='b'),drafts=drafts)
            return order(rows,data,{},set(busy),graph,self.state)[0]
        self.assertEqual(rank()['id'],'b')
        self.assertEqual(rank()['deferred_requests'],[{'id':'a','requests':1}])
        self.assertEqual(rank(drafts=['a'])['id'],'a')
        self.assertEqual(rank(busy=['b'])['id'],'a')
        self.assertEqual(rank(waiting=True)['id'],'a')
        self.state['tried']=['a']
        self.assertEqual(rank()['id'],'a')


@unittest.skipUnless(REFERENCE.exists(),'requires frozen pm-cost archive')
class FrozenTest(unittest.TestCase):
    def test_explicit_short_budget(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)/'short'
            for seconds in (0,-1,28801):
                with self.assertRaises(ValueError):
                    stage(REFERENCE,root,'E_feedback',seconds=seconds)
            stage(REFERENCE,root,'E_feedback',seconds=1800)
            self.assertEqual(differences(REFERENCE,root,seconds=1800),[])
            self.assertIn('seconds',differences(REFERENCE,root))
            p = read(root/'protocol.json')
            self.assertEqual(p['seconds'],1800)
            self.assertEqual(p['config'],dict(read(REFERENCE/'protocol.json')['config'],
                                             CAMPAIGN_SECONDS='1800'))
            self.assertEqual(read(root/'task/head-order.json')['rotate'],'requested')

    def test_preflight(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)/'dry'
            stage(REFERENCE,root,'E_feedback')
            self.assertEqual(differences(REFERENCE,root),[])
            p = read(root/'protocol.json')
            ref = read(REFERENCE/'protocol.json')
            self.assertEqual(p['config'],ref['config'])
            self.assertEqual(p['benchmark_sha256'],ref['benchmark_sha256'])
            env = read(REFERENCE/'log/environment-manifest.json')
            self.assertEqual(env['config']['resources']['native_slots'],4)
            for k,v in env['limits'].items():
                (Path(d)/k).write_text(v)
            self.assertEqual(resolve(p['slots'],group=Path(d),affinity=len(env['cpu_affinity'])),
                             env['config']['resources'])
            text = (root/'work/board.py').read_text()
            self.assertNotIn('PM_CONTROLLED_ROUTE',text)
            self.assertNotIn('PM_QUEUE_WORKERS',text)
            self.assertIn('deferred_requests',text)
            subprocess.run([sys.executable,'-B','-c','import board,head_order'],cwd=root/'work',check=True)
            # Evaluate the guard alone, never the Docker launch or credential setup.
            guard = (root/'launch.py').read_text().split('for folder,manifest,key')[0]
            scope = dict(__file__=str(root/'launch.py'))
            exec(guard,scope)
            for key,val in [('PM_NATIVE_SLOTS','5'),('PM_QUEUE_WORKERS','4'),
                            ('PM_CONTROLLED_ROUTE','auto-v4'),('CAMPAIGN_SECONDS','1800')]:
                changed = dict(p,config={**p['config'],key:val})
                (root/'protocol.json').write_text(json.dumps(changed))
                self.assertIn('config.'+key,differences(REFERENCE,root))
                with self.assertRaisesRegex(ValueError,'protocol changed'):
                    exec(guard,scope)
            (root/'protocol.json').write_text(json.dumps(p))
            (root/'work/probe').write_text('changed')
            with self.assertRaisesRegex(ValueError,'mismatch'):
                exec(guard,scope)
