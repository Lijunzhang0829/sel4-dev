import unittest

from .planning_screen import rankings


class PlanningScreen(unittest.TestCase):
    def test_pending_and_incomplete(self):
        bench = dict(contracts=[dict(id=k, statement='shared', name=k) for k in 'abcde'])
        priorities = rankings(bench, dict(zip('abcde','AABCD')), {'a'}, {'b'},
                              {'c':{'b'}, 'd':{'c'}, 'e':{'c'}}, {'e'})
        self.assertEqual(priorities['tasks'][0], 'c')
        self.assertEqual(set(priorities['tasks']), set('cde'))
        self.assertEqual(set(priorities['fresh']), set('cd'))
        self.assertEqual(set(priorities['breadth']), set('cd'))

    def test_waiting_is_soft(self):
        bench = dict(contracts=[dict(id=k, statement='test', name=k) for k in 'abcd'])
        order = rankings(bench, dict(zip('abcd','ABCD')), set(), {'b'},
                         {'a':{'b'}, 'c':{'a'}}, set())
        self.assertEqual(order['tasks'][0], 'a')
        self.assertEqual(order['ready'][0], 'd')
        self.assertIn('a', order['ready'])
