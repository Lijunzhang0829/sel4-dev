from unittest import TestCase
from regen.v5.work.head_order import demand_scores, observe, order


class PlanningTests(TestCase):
    def setUp(self):
        self.ids = 'abcdefghi'
        self.owners = dict.fromkeys(self.ids,'peer')
        self.owners.update(a='me',b='me')
        self.external = dict.fromkeys(self.ids,())
        self.state = {}

    def rank(self,needs,busy=(),drafts=(),static_tie=True):
        data = dict(owners=self.owners,theory_of=dict(zip(self.ids,self.ids)),drafts=drafts,needs=needs)
        graph = dict(policy='E',rotate='requested',demand=True,respond=True,static_tie=static_tie,external=self.external,
                     layers=dict.fromkeys(self.ids,0))
        rows = [dict(id=k,owner='me',waiting=needs.get(k,()),ready=[],
                     requested_by=[c for c,v in needs.items() if k in v]) for k in 'ab']
        return order(rows,data,{},set(busy),graph,self.state)[0]

    def test_cross_owner_chain_and_cycle(self):
        needs = dict(c='a',d='b',e='d',f='de')
        row=self.rank(needs)
        self.assertEqual(row['id'],'b')
        self.assertEqual(row['plan_info']['downstream'],3)
        self.assertEqual(self.rank(needs,'b')['id'],'a')
        self.assertEqual(self.rank(dict(needs,b='g'))['id'],'a')
        needs['d']='bf'
        scores=demand_scores(self.owners,{},needs,self.external)
        self.assertEqual(scores['b'],(0,3,0))
        self.assertEqual(demand_scores(self.owners,{'d':1},needs,self.external)['b'],(0,0,0))

    def test_last_missing_and_static_hint(self):
        self.external.update(e='a',f='a')
        self.assertEqual(self.rank(dict(c='ad',g='ah',i='b'))['id'],'b')
        self.assertEqual(demand_scores(self.owners,{},dict(c='ad'),self.external)['a'],(0,1,2))

    def test_skip_requires_separate_views_and_novel_actions(self):
        def decide(target,actor='me'):
            observe(self.state,dict(event_type='planning_recommendation',agent_id='me',
                                    recommendations=[['me','a','b']]))
            observe(self.state,dict(event_type='probe_queued',agent_id=actor,logical_target=target))
        decide('c','peer')
        decide('d')
        decide('d')
        self.assertEqual(self.rank({})['id'],'a')
        decide('e')
        self.assertEqual(self.rank({})['id'],'b')
        self.assertEqual(self.rank({},drafts=['a'])['id'],'a')
        self.assertEqual(self.rank({})['plan_info']['previous']['action'],'alternative')
        decide('a')
        self.assertEqual(self.rank({})['plan_info']['previous']['action'],'matched')
        self.assertEqual(self.rank({})['id'],'a')

    def test_static_tie_switch_keeps_runtime_chain(self):
        self.external.update(c='b',d='b')
        self.assertEqual(self.rank({})['id'],'b')
        self.assertEqual(self.rank({},static_tie=False)['id'],'a')
        self.assertEqual(self.rank(dict(c='a',d='b',e='d'),static_tie=False)['id'],'b')

    def test_opening_batch_never_crosses_roles_or_uses_busy_and_waiting(self):
        ids='abcdefghi'
        owners={k:('me' if k<'h' else 'peer') for k in ids}
        graph=dict(policy='E',opening=True,demand=True,respond=True,static_tie=False,
                   statement_lengths={k:300 if k=='a' else 80 for k in ids},
                   layers=dict.fromkeys(ids,0),external=self.external)
        data=dict(owners=owners,needs={'b':'h'},drafts={},theory_of=dict(zip(ids,ids)))
        rows=[dict(id=k,owner=owners[k],waiting=data['needs'].get(k,()),ready=[],
                   requested_by=['b'] if k=='h' else []) for k in ids]
        ranked=order(rows,data,{},set('c'),graph,{})
        heads=[r for r in ranked if r.get('priority')]
        self.assertEqual(len(heads),2)
        self.assertEqual({r['owner']:r['id'] for r in heads}, {'me':'d','peer':'h'})
        for r in heads:
            batch=r['plan_info']['batch']
            self.assertEqual(batch[0],r['id'])
            self.assertLessEqual(len(batch),4)
            self.assertFalse(set('bc') & set(batch))
            self.assertNotIn(r.get('explore'),batch)
            self.assertTrue(all(owners[k]==r['owner'] for k in batch))
