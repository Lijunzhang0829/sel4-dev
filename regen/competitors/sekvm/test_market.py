import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import coord, market
else:
    import coord, market


class MarketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        (self.work/'files').mkdir()
        targets = [f's{i:04}' for i in range(12)]
        self.cfg = dict(benchmark='test', method='hunt', roles={'a':'hunter','b':'hunter'},
                        targets=targets, files=dict.fromkeys(targets,'f.v'), seconds=100,
                        prices=dict.fromkeys(targets,1000), wallet=1000)

    def act(self, actor, *args):
        with patch.dict(os.environ, CODEX_THREAD_ID=actor):
            return coord.transact(self.work, self.cfg, actor, args[0], list(args[1:]))

    def test_bounds_and_rollback(self):
        self.act('a','lock','s0000')
        with self.assertRaises(ValueError):
            self.act('b','lock','s0001','s0000')
        self.assertEqual(self.act('b','balance')['balance'],1000)
        self.assertEqual(len(self.act('b','opportunities')['items']),11)
        self.act('b','lock',*self.cfg['targets'][1:11])
        with self.assertRaises(ValueError):
            self.act('b','lock','s0011')
        self.assertEqual(self.act('b','balance')['balance'],0)

    def test_public_inputs_only(self):
        rows=[dict(id='s1',statement='P',proof='x'),dict(id='s2',statement='forall x, P x -> Q x')]
        self.assertEqual(market.prices(rows),{'s1':500,'s2':1500})
        rows[0]['proof']='long answer'*100
        self.assertEqual(market.prices(rows)['s1'],500)

    def test_expiry(self):
        s=coord.initial(self.cfg)
        coord.hunt(s,'a','lock',['s0001'],0)
        coord.expire(s,86400)
        self.assertFalse(s['locks'])
        self.assertEqual(s['balance']['a'],900)

    def test_bonus(self):
        s=coord.initial(self.cfg)
        market.finish(s,self.cfg,40,0)
        self.assertNotIn('bonus',s)
        s['completed']=dict.fromkeys(self.cfg['targets'],'run')
        market.finish(s,self.cfg,50,0)
        market.finish(s,self.cfg,70,0)
        self.assertEqual(s['balance'],{'a':1300,'b':1300})

    def test_failed_accept_and_parent_scope(self):
        self.act('a','post','s0000','50','Lemma pm_test : True')
        text=self.act('b','offer','aux1','constructor.')
        s=self.act('a','status')
        with patch.object(coord,'receipt',return_value=({'s0001':{'aux':text}},False)), \
                patch.object(coord.subprocess,'run'):
            coord.submit(self.work,s,'b','commit',['r1'],10)
            self.assertNotIn('aux1',s['paid'])
        with patch.object(coord,'receipt',return_value=({'s0000':{'aux':text}},False)), \
                patch.object(coord.subprocess,'run',side_effect=ValueError('stale')), \
                patch.object(coord,'start_time',return_value=0):
            with self.assertRaisesRegex(ValueError,'stale'):
                self.act('b','commit','r2')
        self.assertEqual(self.act('b','status')['paid'],{})


if __name__=='__main__':
    unittest.main()
