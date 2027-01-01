from copy import deepcopy
import unittest
from .replay import plan, lean
from .stage import DEFAULT, spec_for

SPEC = {'contracts':[
    {'id':'a','name':'writeRead','statement':'theorem writeRead (v : Nat) : (some v : Option Nat).getD 0 = v'},
    {'id':'b','name':'readAfterWrite','statement':'theorem readAfterWrite (v : Nat) : (some v : Option Nat).getD 0 + 1 = v + 1'}]}
BATCH = {'b':dict(aux='',imports=['a'],proof='by rw [writeRead]'),
         'a':dict(aux='',imports=[],proof='by rfl')}


class Checks(unittest.TestCase):
    def test_order(self):
        self.assertEqual([g['id'] for g,_ in plan(SPEC,BATCH)],['a','b'])
        with self.assertRaises(ValueError):
            plan(SPEC,{'b':BATCH['b']})
        circular=deepcopy(BATCH)
        circular['a']['imports']=['b']
        with self.assertRaises(ValueError):
            plan(SPEC,circular)

    def test_lean(self):
        self.assertEqual(lean(plan(SPEC,BATCH)),0)
        for bad in ['by sorry','by exact False.elim','by exact fake v']:
            data=deepcopy(BATCH)
            data['a']['proof']=bad
            if 'fake' in bad:
                data['a']['aux']='axiom fake (v : Nat) : (some v : Option Nat).getD 0 = v'
            self.assertNotEqual(lean(plan(SPEC,data)),0)

    def test_og(self):
        _,old=spec_for('echronos',DEFAULT/'rq1-data')
        _,new=spec_for('echronos',DEFAULT/'rq1-data',correct_og=True)
        self.assertNotEqual(old['benchmark_id'],new['benchmark_id'])
        diff=[y for x,y in zip(old['contracts'],new['contracts'],strict=True) if x!=y]
        self.assertEqual([r['id'] for r in diff],['t0210'])
        self.assertIn('{i. i < (length',diff[0]['statement'])
