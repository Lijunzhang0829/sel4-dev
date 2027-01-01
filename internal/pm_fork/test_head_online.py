import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from regen.v5.work.head_order import order, feedback
from .head_ablation import recommendations


class HeadTest(unittest.TestCase):
    def test_two_policies_match_offline(self):
        owners = {k:('w1' if k<'f' else 'w2') for k in 'abcdefghij'}
        groups = {k:k for k in owners}
        groups.update(a='c',f='g')
        graph = dict(external={k:[] for k in owners},layers=dict.fromkeys(owners,0))
        graph['external'].update(b=['e'],c=['d'],g=['d'],j=['g'])
        needs = dict(d={'a'},b={'e'})
        history = dict(errors={'c':3},tried=['d'],submitted=['h'])
        data = dict(theory_of=groups,owners=owners,drafts={'d':1})
        for policy in ('E','E_late_local'):
            graph['policy'] = policy
            for selected in (set(),set('af'),set('afd'),set('abcdefghi')):
                for busy in (set(),set('be'),set('bcde')):
                    rows = [dict(id=k,owner=owners[k],waiting=list(needs.get(k,set())-selected),
                                 requested_by=[v for v in needs.keys()-selected if k in needs[v]],
                                 ready=list(needs.get(k,set()) & selected)) for k in owners.keys()-selected]
                    order(rows,data,dict.fromkeys(selected),busy,graph,history)
                    actual = {r['owner']:(r['id'],r.get('explore')) for r in rows if r.get('priority')}
                    reference = recommendations(policy,owners,groups,graph,selected,busy,needs,
                                                {'d','h'},Counter(c=3),{'d'})
                    self.assertEqual(actual,reference)

    def test_cursor_reset_and_partial_lines(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'timeline'
            cache = Path(tmp)/'cache.json'
            def read():
                return feedback(path,cache,lambda p,v:p.write_text(json.dumps(v)))
            def add(kind,**fields):
                with path.open('a') as f:
                    print(json.dumps(dict(event_type=kind,**fields)),file=f)
            add('probe_started',logical_target='a')
            add('board_need',ids=['a'],provider='b')
            for _ in range(3):
                add('probe_finished',logical_target='a',status='error')
            self.assertEqual(read()['errors']['a'],3)
            self.assertEqual(read()['errors']['a'],3)
            with path.open('a') as f:
                f.write('{"event_type":"selection_committed",')
            self.assertEqual(read()['errors']['a'],3)
            with path.open('a') as f:
                f.write('"versions":{"b":"hash"}}\n')
            self.assertEqual(read()['errors']['a'],0)
            path.write_text('')
            self.assertEqual(read()['tried'],[])
