import unittest

from regen.v5.work.theory_graph import cycle, dependencies, reconcile, validate


class TheoryGraph(unittest.TestCase):
    def test_long_cycle_with_ungrouped_middle(self):
        edges = dict(a=['b'], b=['c'], c=['d'], d=['e'])
        groups = dict(a='A',e='A',x='B',y='B')
        self.assertFalse(cycle({},edges))
        with self.assertRaisesRegex(ValueError,'cycle'):
            validate(groups,edges)
        result,_,_,audit = reconcile(groups,edges)
        self.assertEqual(result,dict(x='B',y='B'))
        self.assertEqual(audit[0]['split'],['A'])
        self.assertEqual(len(audit[0]['group_cycle']),5)

    def test_shared_library_on_internal_edge(self):
        lib = dict(imports=['a'],arch=False,aux='lemma shared: "True" by simp')
        selected = dict(a=dict(imports=[]),b=dict(imports=['a'],libraries=[lib]))
        edges = dependencies(selected,dict(a=['b']))
        groups = dict(a='A',b='A')
        self.assertFalse(cycle({},edges))
        self.assertTrue(any(k.startswith('Library_') for k in cycle(groups,edges)))
        selected['b'].pop('libraries')
        validate(groups,dependencies(selected,dict(a=['b'])))

    def test_cyclic_requests_do_not_invalidate_independent_groups(self):
        groups = dict(a='G',b='G',c='H',d='H')
        edges = dict(a=['b'],b=['a'],c=['d'])
        result,usable,blocked,audit = reconcile(groups,edges)
        self.assertEqual(blocked,{'a','b'})
        self.assertEqual(result,dict(c='H',d='H'))
        self.assertTrue(audit[0]['spec_cycle'])
        validate(result,usable)
        self.assertEqual(edges['b'],['a'])
        self.assertEqual(reconcile(groups,dict(a=['b']))[0],groups)
