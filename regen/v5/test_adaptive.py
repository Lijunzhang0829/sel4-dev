"""Local tests for automatic capacity, per-job demand and short handoffs."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from .task.capacity import resolve, GIB
from . import test_workflow as fixture
from .test_workflow import candidate
from .work import manager, routing, health, native


class Budget(unittest.TestCase):
    def test_auto_respects_affinity_quota_and_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = Path(tmp)
            (group/'memory.max').write_text(str(34*GIB))
            (group/'cpu.max').write_text('max 100000')
            def slots(n):
                return resolve('auto', group, n, 64*GIB)['native_slots']
            self.assertEqual(slots(16), 4)
            self.assertEqual(slots(2), 1)
            (group/'cpu.max').write_text('470000 100000')
            self.assertEqual(slots(16), 2)
            self.assertEqual(resolve('6',group,16,64*GIB)['native_slots'],6)
            for value in ['0','-1','2.5','']:
                with self.assertRaises(ValueError):
                    resolve(value,group)

    @patch.object(routing.tr,'emit',new=lambda *args,**kwargs:None)
    def test_only_idle_ready_long_lane_can_be_borrowed(self):
        from .test_capacity import held
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain, extra = root/'probe', root/'probe-long'
            for d in [plain, extra]:
                d.mkdir()
                (d/'generation').write_text('g')
            def pick(warm=False):
                return routing.probe_dispatch(root, '1', [], False, warm)
            with held(plain/'server.lock'), held(extra/'server.lock'):
                self.assertEqual(pick(), (plain, None))
                with held(plain/'lock'):
                    native.atomic(extra/'ready.json',dict(generation='old'))
                    self.assertEqual(pick(), (plain, None))
                    native.atomic(extra/'ready.json',dict(generation='g'))
                    self.assertEqual(pick(True), (plain, None))
                    lane, guard = pick()
                    with guard:
                        self.assertEqual(lane, extra)
                        self.assertEqual(pick(), (plain, None))
                    (extra/'stop').touch()
                    self.assertEqual(pick(), (plain, None))

    def test_small_auto_checks_during_build(self):
        from .test_capacity import held
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, PM_JOB='a'*64), \
                patch.object(routing.tr, 'emit'):
            home = Path(tmp)
            with held(home/'manager.lock'), patch('regen.v5.work.schedule.admitted',return_value={'release':True}), \
                    patch.object(routing, 'can_start_cold', side_effect=[False, True]):
                with self.assertRaisesRegex(health.CapacityWait, "build_capacity"):
                    with routing.route(home, {'a':'v'}, ['a'], 1, True):
                        self.fail('sent a check without capacity')
                with routing.route(home, {'a':'v'}, ['a'], 1, True) as choice:
                    self.assertIsNone(choice)

    def test_no_lost_request_and_cold_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(routing.tr,'emit'):
            home = Path(tmp)
            (home/'jobs').mkdir()
            for name, stamp in [('a',10),('b',20),('a',30)]:
                key = name*64
                native.atomic(home/'jobs'/(key+'.json'), dict(state='queued'))
                with patch.dict(os.environ, PM_JOB=key), self.assertRaises(health.CapacityWait):
                    routing.request_service(home, {name:'x'}, [], stamp)
            self.assertEqual(manager.next_demand(home, False), {'a':'x'})
            with patch.dict(os.environ, PM_JOB='a'*64), patch.object(routing,'can_start_cold',return_value=True):
                routing.request_service(home, {'a':'x'}, [], 100)
            self.assertEqual(manager.next_demand(home, False), {'b':'x'})
            native.atomic(home/'jobs'/('b'*64+'.json'),dict(state='accepted'))
            self.assertIsNone(manager.next_demand(home, False))


class Handoff(unittest.TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm
    commit = fixture.Workflow.commit
    batch = fixture.Workflow.batch

    def test_elastic_roles_and_immutable_plan(self):
        with patch.dict(os.environ, PM_MAX_AGENTS='2', PM_AGENT='main'):
            self.pm('plan','main')
            self.pm('join','peer')
            self.pm('join','third',fail=True)
            self.pm('assign','peer','c0001','c0002','--from','main')
            self.commit({'c0001':candidate()})
            self.pm('retire','peer')
            self.pm('join','third')
            data = json.loads((self.home/'board.json').read_bytes())
            self.assertEqual(data['events'][0]['workers'],['main'])
            self.assertEqual(data['owners']['c0001'],'peer')
            self.assertEqual(data['owners']['c0002'],'main')
            self.assertEqual(data['active_workers'],['main','third'])
            native.atomic(self.home/'selected.json', {})
            self.assertIn('c0001',[t['id'] for t in json.loads(self.pm('tasks','main'))])
            self.pm('assign','third','c0001','--from','main')

    def test_brief_cycles_paging_and_pending(self):
        self.pm('plan','main','peer')
        self.pm('assign','main',*[t['id'] for t in json.loads(self.pm('tasks','peer'))],'--from','peer')
        self.pm('need','main','c0001','c0002','x')
        self.pm('need','main','c0002','c0003','y')
        self.pm('need','main','c0003','c0002','cycle')
        self.pm('note','main','X'*9000)
        self.pm('unneed','main','c0003','c0002')
        page = json.loads(self.pm('brief','main','--since','0'))
        self.assertEqual(page['suggested'][0]['id'],'c0003')
        self.assertEqual(page['suggested'][0]['downstream'],2)
        self.assertEqual(page['next_since'],4)
        page = json.loads(self.pm('brief','--since','4'))
        self.assertTrue(page['events'][1]['truncated'])
        self.assertEqual(page['next_since'],page['latest'])
        path = self.work/'batch'
        native.atomic(path,{'c0003':candidate()})
        self.pm('submit',path)
        page = json.loads(self.pm('brief'))
        self.assertEqual(page['pending'],1)
        self.assertNotIn('c0003',[t['id'] for t in page['suggested']])
