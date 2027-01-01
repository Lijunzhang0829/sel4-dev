from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from .spec_graph import build, equations, layers
from .head_ablation import diagnostic, locality, recommendations


class GraphTest(TestCase):
    def test_lexical_scope(self):
        text = """
        (* definition "fake = fake" (* nested *) *)
        text ‹definition "no = no"›
        definition alpha :: "nat => nat" where "alpha x = beta x"
        lemma "alpha x = unrelated x"
        proof
          definition "hidden = foo"
        qed
        defs beta_def: "beta ≡ gamma"
        fun gamma where "gamma x = delta x" | "gamma y = omega y"
        value "z = unrelated"
        definition "omega' x = delta x"
        """
        self.assertEqual(list(equations(text)), [('alpha',{'beta'}),('beta',{'gamma'}),
                         ('gamma',{'delta'}),('gamma',{'omega'}),("omega'",{'delta'})])
        with self.assertRaises(ValueError):
            list(equations('(* unfinished'))

    def test_arch_filter_and_ambiguity(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            for sub in ['abstract/ARM','design/ARM','abstract/X64','design/skel']:
                (root/sub).mkdir(parents=True)
            (root/'abstract/F.thy').write_text('definition "alpha = beta"')
            (root/'design/ARM/G.thy').write_text('definition "beta = True"')
            for sub in ['abstract/X64','design/skel']:
                (root/sub/'H.thy').write_text('definition "beta = alpha"')
            contracts = [dict(id=k,name=k+'_corres',statement='corres '+k) for k in ('alpha','beta')]
            self.assertEqual(build(root,contracts)['edges'],{'alpha':['beta'],'beta':[]})
            (root/'design/Q.thy').write_text('definition "beta = alpha"')
            self.assertEqual(build(root,contracts)['unknown'],['beta'])

    def test_scc(self):
        edges,height,cycles = layers({'a':['b'],'b':['a','c'],'c':[]})
        self.assertEqual((edges['a'],height,cycles),([],{'a':1,'b':1,'c':0},[['a','b']]))


class RankingTest(TestCase):
    def rank(self,p,needs=None,drafts=(),busy=(),errors=None):
        ids = ['a','b','c']
        graph = dict(external={'a':['b'],'b':[],'c':[]},layers={'a':1,'b':0,'c':0})
        return recommendations(p,dict.fromkeys(ids,'w'),dict(zip(ids,ids)),graph,set(),
                               set(busy),needs or {},set(drafts),Counter(errors or {}),set())['w']

    def test_runtime_precedence(self):
        self.assertEqual(self.rank('A')[0],'a')
        self.assertEqual(self.rank('B')[0],'b')
        self.assertEqual(self.rank('B',{'c':{'a'}})[0],'a')
        self.assertEqual(self.rank('E',drafts=['a'])[0],'a')
        self.assertEqual(self.rank('E',{'a':{'b'}},drafts=['a'])[0],'b')
        self.assertEqual(self.rank('E',busy=['b'])[0],'c')
        self.assertEqual(self.rank('E',errors={'b':3})[0],'c')
        self.assertEqual(self.rank('E_no_static')[0],'a')

    def test_batch_is_not_prior(self):
        groups = dict.fromkeys('abc','g')
        first = {'b':10,'c':20}
        self.assertEqual(locality('bc','w',first,{'a':(10,'w')},groups),
                         Counter(batch_only=1,both=1))
        self.assertEqual(locality('bc','w',first,{'a':(9,'other')},groups),Counter(batch_only=2))

    def test_diagnostic(self):
        with TemporaryDirectory() as d:
            pid = 'a'*32
            file = Path(d)/'probe'/pid/'diagnostic.log'
            file.parent.mkdir(parents=True)
            self.assertEqual(diagnostic(Path(d),pid,set()),'missing_log')
            file.write_text('PROBE_ERROR Undefined fact: "Foo.beta"')
            self.assertEqual(diagnostic(Path(d),pid,{'beta'}),'missing_import_name')
            self.assertEqual(diagnostic(Path(d),pid,{'alpha'}),'other_undefined')

    def test_local_order_switch(self):
        owners = dict.fromkeys('abc','w')
        groups = {'a':'g','b':'other','c':'g'}
        graph = dict(external={'a':['b'],'b':[],'c':[]},layers={'a':1,'b':0,'c':0})
        def first(p):
            return recommendations(p,owners,groups,graph,{'c'},set(),{},set(),Counter(),set())['w'][0]
        self.assertEqual(first('E'),'a')
        self.assertEqual(first('E_late_local'),'b')
        graph['external']['a'] = []
        groups.update(a='other', b='g')
        self.assertEqual(first('E_late_local'),'b')
