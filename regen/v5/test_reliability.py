"""Offline fault injection. Synthetic Isabelle results never enter experiment state."""
import fcntl
import json
from pathlib import Path
import tempfile
import unittest
from . import test_workflow as fixture
from .tooling.vero.isabelle.watchdog import Watchdog
from .work import health


class Failures(unittest.TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm

    def submit(self, *args):
        batch = self.work/'batch'
        batch.write_text(json.dumps({'c0001':fixture.candidate()}))
        return self.pm('submit',batch,*args)

    def run_job(self, token):
        self.pm('worker','--once','--floor-gib','0')
        return json.loads(self.pm('poll', token))[0]

    def test_kill_retry_once(self):
        tool = self.base/'isabelle'
        tool.write_text('#!/bin/sh\nexit 137\n')
        job = self.submit()
        self.assertEqual(self.run_job(job)['state'], 'queued')
        self.assertFalse((self.home/'selected.json').exists())
        p = self.home/'jobs'/(job+'.json')
        p.write_text(json.dumps(dict(json.loads(p.read_bytes()), retry_at=0)))
        tool.write_text('#!/bin/sh\necho HARNESS_COMPLETE\n')
        row = self.run_job(job)
        self.assertEqual((row['state'],row['attempts']), ('accepted',2))
        self.assertEqual(row['retries'][0]['error'], 'checker_killed')
        events = [json.loads(x) for x in (self.work/'state/timeline.jsonl').read_text().splitlines()]
        self.assertEqual(sum(x['event_type']=='selection_committed' for x in events),1)
        self.assertIsNone([x for x in events if x['event_type']=='job_claimed'][-1]['queue_wait_s'])

    def test_failed_proof_not_retried(self):
        (self.base/'isabelle').write_text('#!/bin/sh\necho "*** Failed"\nexit 1\n')
        self.assertEqual(self.run_job(self.submit())['state'], 'failed')

    def test_missing_resident_retry_bounded(self):
        job = self.submit('--resident')
        for expected in ['queued','queued','failed']:
            row = self.run_job(job)
            self.assertEqual(row['state'], expected)
            p = self.home/'jobs'/(job+'.json')
            p.write_text(json.dumps(dict(json.loads(p.read_bytes()), retry_at=0)))
        self.assertEqual(row['attempts'],3)
        self.assertFalse((self.home/'selected.json').exists())

    def test_probe_generation(self):
        g = self.base/'generation'
        g.write_text('A')
        with (self.base/'server.lock').open('w') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            self.assertTrue(health.live_probe(self.base,'A'))
            g.write_text('B')
            self.assertFalse(health.live_probe(self.base,'A'))
        self.assertFalse(health.live_probe(self.base,'B'))

    def test_advice_and_fixed_policy(self):
        self.pm("plan","main","peer")
        board = json.loads((self.home/"board.json").read_bytes())
        for k in ("c0002","c0003"):
            self.pm("need",board["owners"][k],k,"c0001","reuse")
        for _ in range(3):
            self.submit()
        advice = json.loads(self.pm("advise"))
        self.assertIn("consider_shared_draft",advice["options"])
        self.assertIn("consider_resident",advice["options"])
        with unittest.mock.patch.dict("os.environ", PM_CHECKER_POLICY="fixed-cold"):
            self.assertNotIn("consider_resident",json.loads(self.pm("advise"))["options"])
            self.pm("submit",self.work/"batch","--resident",fail=True)
            self.pm("serve",fail=True)
        with unittest.mock.patch.dict("os.environ", PM_ARM="codex"):
            self.pm("advise",fail=True)

    def test_pressure(self):
        for name,value in [('max',34),('current',7),('stat',0)]:
            (self.base/('memory.'+name)).write_text(str(value*health.GIB) if name!='stat' else 'inactive_file 0')
        def allowed():
            return health.admit(self.base,4,18,self.base)[0]
        self.assertTrue(allowed())
        with (self.base/'slot-1.lock').open('w') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            lock.write('18')
            lock.flush()
            self.assertFalse(allowed())
        self.assertTrue(allowed())
        (self.base/'memory.current').write_text(str(32*health.GIB))
        self.assertFalse(allowed())


class Watch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        (self.base/'sessions').mkdir()
        self.swap = self.base/'memory.swap.max'
        self.swap.write_text('0')
        self.t = 0
        self.events = []
        self.w = Watchdog(self.base, lambda k,**kw:self.events.append(k),lambda:self.t,self.base)

    def put(self, kind, name='peer'):
        with (self.base/'sessions'/(name+'.jsonl')).open('a') as f:
            print(json.dumps(dict(payload=dict(type=kind,call_id='x'))),file=f)
        self.w.poll()

    def test_no_tool_false_positive(self):
        self.put('function_call')
        self.t = 400
        self.assertIsNone(self.w.poll())
        self.put('function_call_output')
        self.t += 91
        self.assertIsNone(self.w.poll())
        self.assertIn('model_silence',self.events)
        self.put('message')
        self.assertIn('activity_resumed',self.events)
        self.t += 301
        self.assertEqual(self.w.poll(),'stalled')

    def test_interrupted_peer_alert_until_new_turn(self):
        self.put('task_started')
        self.put('turn_aborted')
        self.put('token_count')
        self.put('message', 'main')
        self.assertEqual(self.w.alerts(), dict(silent=[], interrupted=['peer']))
        self.put('task_started')
        self.assertEqual(self.w.alerts()['interrupted'], [])
        self.assertEqual(self.events, ['thread_interrupted', 'activity_resumed'])
        self.t = 95
        self.put('message', 'main')
        self.assertEqual(self.w.alerts()['silent'], ['peer'])
        self.put('task_complete')
        self.assertEqual(self.w.alerts(), dict(silent=[], interrupted=[]))

    def test_peer_progress(self):
        self.put('task_started')
        self.t += 301
        self.put('message','main')
        self.assertIsNone(self.w.poll())

    def test_active_root_handles_stalled_peer(self):
        roles = dict(main='repository_agent', peer='subagent')
        self.put('task_started')
        self.t = 590
        self.put('message', 'main')
        self.t = 601
        self.assertIsNone(self.w.poll(roles=roles))
        self.assertIsNone(self.w.poll(roles=roles))
        self.assertEqual(self.events.count('peer_recovery_requested'), 1)
        self.assertEqual(self.w.alerts()['silent'], ['peer'])
        self.t = 899
        self.assertEqual(self.w.poll(roles=roles), 'stalled')
        self.assertIn('invocation_stall', self.events)

    def test_stalled_root_cannot_delegate(self):
        self.put('task_started','main')
        self.t = 590
        self.put('message')
        self.t = 601
        self.assertEqual(self.w.poll(roles=dict(main='repository_agent',peer='subagent')), 'stalled')

    def test_isolated_stall_waits_for_checkpoint(self):
        self.put('message')
        self.t = 590
        self.put('message', 'main')
        self.t = 601
        self.assertIsNone(self.w.poll(lambda: False))
        self.assertEqual(self.w.poll(), 'stalled')
        self.assertIn('isolated_stall', self.events)

    def test_restart_without_new_session_lines(self):
        self.put('message')
        self.setUpWatch()
        self.t = 310
        self.assertEqual(self.w.poll(), 'stalled')

    def setUpWatch(self):
        self.w = Watchdog(self.base, lambda *a,**kw:None, lambda:self.t, self.base)

    def test_swap_and_oom(self):
        (self.base/'memory.events').write_text('oom_kill 2')
        self.w.poll()
        self.assertEqual(self.events,['oom_kill'])
        self.swap.write_text('max')
        self.assertEqual(self.w.poll(),'resource_drift')
