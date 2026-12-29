"""Deterministic checks for OPT-01 through OPT-15. Real theory replay is separate."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from .test_capacity import held
from . import test_workflow as fixture
from .work import manager, native, routing, schedule


class Scheduling(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for mock in [patch.dict(os.environ,PM_SCHEDULER='adaptive'),
                     patch.object(schedule.tr,'emit')]:
            mock.start()
            self.addCleanup(mock.stop)

    def test_reconstruction_guard_and_final(self):
        entries = {str(i):i for i in range(287)}
        subset = lambda n: dict(list(entries.items())[:n])
        recovery = dict(active_elapsed=16116,versions=subset(270),verified=True)
        def decide(n,live,budget=12000):
            return schedule.decision(subset(n),287,subset(215),9767,recovery,live,16290,budget,5500)
        self.assertEqual(decide(271,subset(271)),'recent_reconstruction')
        self.assertEqual(decide(271,subset(271),100),'insufficient_budget')
        self.assertIsNone(decide(271,subset(269)))
        self.assertIsNone(decide(287,entries,1))

    def test_no_spurious_release_and_cancel(self):
        home = self.home
        inv = SimpleNamespace(home=home,lock=contextlib.nullcontext)
        with held(home/'build.lock'):
            self.assertFalse(schedule.admitted(home))
            schedule.save(home/'build_admitted.json',dict(generation='a'*32))
            self.assertFalse(schedule.admitted(home))
        for reason in ('insufficient_budget','recent_reconstruction',None):
            with patch.object(schedule,'evaluate',return_value=(reason,dict(selected_coverage=1,published_build_coverage=0,selection_hash='x'))):
                with self.assertRaises(InterruptedError):
                    with schedule.build(inv,True) as run:
                        self.assertEqual(bool(schedule.admitted(home)),run)
                        self.assertEqual(run,reason is None)
                        raise InterruptedError
                self.assertFalse(schedule.admitted(home))
                self.assertFalse((home/'build_admitted.json').exists())
                self.assertFalse(list(home.glob('*.lease')))

    def test_wait_for_active_client(self):
        home = self.home
        inv = SimpleNamespace(home=home,lock=contextlib.nullcontext)
        folder = home/'resident'
        folder.mkdir()
        schedule.save(home/'service.json',dict(path=str(folder)))
        def builder():
            with schedule.build(inv,False):
                self.assertTrue((folder/'receipt').exists())
        with patch.object(schedule,'evaluate',return_value=(None,dict(selected_coverage=100,selection_hash='x'))), \
                patch.object(routing,'can_start_cold',return_value=False), held(home/'service.lock'), \
                ThreadPoolExecutor(1) as pool:
            with held(folder/'client.lock'):
                future = pool.submit(builder)
                end = time.monotonic()+2
                while not schedule.admitted(home) and time.monotonic()<end:
                    time.sleep(.01)
                self.assertTrue(schedule.admitted(home))
                self.assertFalse((folder/'stop').exists())
                (folder/'receipt').touch()
            future.result(timeout=2)
            self.assertTrue((folder/'stop').exists())

    def test_one_wake_per_ticket(self):
        job = dict(waiting_for='build',started=time.time(),id='job')
        for _ in range(4):
            schedule.notify(self.home,'build')
        with ThreadPoolExecutor(10) as pool:
            self.assertEqual(sum(pool.map(lambda _:schedule.claim_ticket(self.home,job),range(20))),1)
        self.assertFalse(schedule.claim_ticket(self.home,job))
        schedule.notify(self.home,'build')
        self.assertTrue(schedule.claim_ticket(self.home,job))

    def test_probe_policies(self):
        p,q = self.home/'probe',self.home/'probe-long'
        for d in p,q:
            d.mkdir()
            (d/'generation').write_text('current')
            schedule.save(d/'ready.json',dict(generation='current'))
        prefix = ['prefix']
        schedule.save(p/'prefixes.json',dict(generation='current',keys=[routing.tr.fingerprint(['1',prefix])]))
        schedule.save(q/'forecast.json',dict(generation='current',body=1,segment=12))
        def pick(policy):
            with patch.dict(os.environ,PM_PROBE_POLICY=policy):
                lane,lock = routing.probe_dispatch(self.home,'1',prefix,False,False)
                if lock:
                    lock.close()
                return lane
        with held(p/'server.lock'),held(q/'server.lock'),held(p/'lock'):
            with patch.dict(os.environ):
                os.environ.pop('PM_PROBE_POLICY',None)
                self.assertEqual(routing.probe_policy(),'D')
                self.assertEqual(routing.probe_dispatch(self.home,'1',prefix,False,False)[0],p)
            self.assertEqual([pick(k) for k in 'ABCD'],[p,q,p,p])
            (p/'generation').write_text('next')
            self.assertEqual(routing.probe_cost(p,'1',prefix)['hit'],0)
            schedule.save(q/'forecast.json',dict(generation='current',body=1,segment=1))
            self.assertEqual(pick('D'),q)

    def test_probe_suffix_cost_survives_unrelated_queries_but_not_restart(self):
        p, q = self.home/'probe', self.home/'probe-long'
        for lane in p,q:
            lane.mkdir()
            (lane/'generation').write_text('one')
        costs = dict(generation='one')
        routing.observe_prefix(costs,'ctx',['big'],0,12)
        routing.observe_prefix(costs,'ctx',['other'],0,1)
        schedule.save(p/'forecast.json',costs)
        self.assertEqual(routing.probe_cost(p,'ctx',['big'])['missing'],12)
        self.assertEqual(routing.probe_cost(q,'ctx',['big'],reference=p)['missing'],12)
        self.assertEqual(routing.probe_cost(q,'else',['big'],reference=p)['missing'],1)
        (p/'generation').write_text('two')
        self.assertEqual(routing.probe_cost(q,'ctx',['big'],reference=p)['missing'],1)
        for i in range(75):
            routing.observe_prefix(costs,'ctx',[str(i)],0,1)
        self.assertEqual(len(costs['suffixes']),64)

    def test_avoid_reclaiming_busy_large_job_and_pending_startup(self):
        job = dict(id='job', state='queued', auto=True, closure_count=80, waiting_for='resident_startup')
        with held(self.home/'manager.lock'):
            demand = routing.demand_path(self.home,job['id'])
            demand.parent.mkdir()
            schedule.save(demand,dict(first=time.time()-100))
            self.assertTrue(schedule.blocked(self.home,job))
            schedule.save(demand,dict(first=time.time()-301))
            self.assertFalse(schedule.blocked(self.home,job))
            schedule.save(self.home/'service.json',dict(path=str(self.home)))
            job['waiting_for'] = 'resident_queue'
            with held(self.home/'service.lock'):
                with held(self.home/'client.lock'):
                    self.assertTrue(schedule.blocked(self.home,job))
                    self.assertFalse(schedule.blocked(self.home,dict(job,closure_count=2)))
                self.assertFalse(schedule.blocked(self.home,job))

    def test_elastic_guard(self):
        home = self.home/'refine'
        lane = self.home/'probe'
        home.mkdir()
        lane.mkdir()
        a,b = lane/'waiting-1',lane/'waiting-2'
        scale = manager.ElasticProbe()
        with held(a),held(b),patch.object(manager.subprocess,'Popen') as start, \
                patch.object(routing,'pool',return_value={'slots':3,'can_probe':False}) as pool:
            for p in (a,b):
                os.utime(p,(1,1))
            scale.sample(home,10)
            scale.sample(home,20)
            start.assert_not_called()
            pool.return_value['can_probe'] = True
            scale.sample(home,30)
            start.assert_called_once_with(['./pm','probe-server','--lane','2'])

    def test_heap_generation_accounting(self):
        versions = {str(k):'v1' for k in range(100)}
        costs = dict.fromkeys(versions,1)
        work = [('same',versions)]*3
        self.assertEqual(manager.marginal_cost(work,versions,costs),(100,100))
        work.extend([('same',{**versions,'1':'v2'}),('new',versions)])
        self.assertEqual(manager.marginal_cost(work,versions,costs),(201,200))

    def test_net_only_with_positive_credit(self):
        hot = {'a':'v1'}
        rows = [dict(requested=hot,status='passed',loaded=['a'],seconds={'a':200},
                     generation=str(i)) for i in range(3)]
        schedule.save(self.home/'reload-observations.json',dict(recent=rows))
        def pick(seconds):
            return manager.net_candidate(self.home,hot,{'a':[]},3,seconds)
        self.assertEqual(pick(5000),['a'])
        self.assertEqual(pick(100),[])
        for row in rows:
            row['generation']='one'
        schedule.save(self.home/'reload-observations.json',dict(recent=rows))
        self.assertEqual(pick(5000),[])

    def test_supervised_validation_needs_new_exact_receipt_and_frozen_selection(self):
        with patch.dict(os.environ,CAMPAIGN_ID='test',CAMPAIGN_SECONDS='30'), \
                patch.object(sys,'path',[str(Path(__file__).parent/'tooling'),*sys.path]):
            from .task import agent_harness_campaign as app
        state = self.home
        expected = {'c0001'}
        old = state/'old/repo'
        (state/'built').symlink_to(old)
        with patch.multiple(app,STATE=state,LOG=state), \
                patch.object(app,'verified_snapshot') as verify, \
                patch.object(app,'stop_agent_processes') as stop, \
                patch.object(app.subprocess,'Popen') as spawn:
            path = state/'selected.json'
            path.write_text('{"c0001":{}}')
            self.assertIsNone(app.completed_selection(expected,time.monotonic()-1))
            self.assertIsNone(app.completed_selection({'c0002'},time.monotonic()+5))
            selection = app.completed_selection(expected,time.monotonic()+5)
            def run(limit=60,signals=()):
                return app.validate_selection(expected,selection,dict(PM_JOB='x'),limit,signals)['status']
            self.assertEqual(run(signals=[1]),'interrupted')
            spawn.assert_not_called()
            proc = spawn.return_value
            proc.returncode = proc.poll.return_value = 0
            verify.return_value = old, set()
            self.assertEqual(run(),'validation_failed')
            verify.assert_called_with(expected,exact=True)
            verify.return_value = state/'fresh/repo', set()
            self.assertEqual(run(),'passed')
            env = spawn.call_args.kwargs['env']
            self.assertNotIn('PM_JOB',env)
            self.assertEqual(env['PM_BUILD_PHASE'],'validation')
            proc.poll.return_value = None
            self.assertEqual(run(0),'validation_timeout')
            stop.assert_called_once()
            proc.kill.assert_called_once()
            def change():
                path.write_text('{"c0001":{"changed":true}}')
                return 0
            proc.poll.side_effect = change
            self.assertEqual(run(),'snapshot_invalid')
            spawn.reset_mock()
            self.assertEqual(run(),'snapshot_invalid')
            spawn.assert_not_called()

    def test_quota_recoverable_only_for_complete_error(self):
        with patch.dict(os.environ,CAMPAIGN_ID='test',CAMPAIGN_SECONDS='30'), \
                patch.object(sys,'path',[str(Path(__file__).parent/'tooling'),*sys.path]):
            from .task import agent_harness_campaign as app
        events = self.home/'events'
        events.write_bytes(b'{"type":"item.completed","message":"hit your usage limit"}\n{"type":"error","message":"Reconnecting..."}\n')
        offset = events.stat().st_size
        with events.open('ab') as f:
            f.write(b'{"type":"turn.failed","error":{"code":"usage_limit_reached"}}')
        self.assertEqual(app.quota_seen(events,0),(False,offset))
        with events.open('ab') as f:
            f.write(b'\n')
        self.assertTrue(app.quota_seen(events,offset)[0])
        with patch.object(app,'LOG',self.home), patch.object(app,'STATE',self.home), \
                patch.object(Path,'touch'),held(self.home/'build.lock'):
            for deadline,limit in [(0,120),(1,0)]:
                proc = Mock()
                proc.poll.return_value = None
                app.drain_quota(proc,time.monotonic()+deadline,[],Mock(),'run',{},1,limit)
                proc.terminate.assert_called_once()
                row = routing.load(self.home/'quota-drain.json')
                self.assertTrue(row['pending'] and row['charged'])
                self.assertLess(row['elapsed_s'],.5)


class Cli(unittest.TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm
    batch = fixture.Workflow.batch
    commit = fixture.Workflow.commit

    @patch.dict(os.environ, PM_PROVIDER_UPDATES='1', PM_REUSE_ADVICE='1')
    def test_provider_versions_and_advice(self):
        self.pm('plan','main')
        self.pm('need','main','c0001','c0002','depends')
        path = self.work/'draft'
        path.write_text('by simp')
        self.pm('share','main','c0002',path)
        def updates():
            return json.loads(self.pm('brief','main'))['updates']
        self.assertEqual(updates()[0]['kind'],'draft')
        self.assertEqual(updates(),[])
        item = dict(fixture.candidate(),aux='lemma shared: "True" by simp')
        self.commit({'c0002':item,'c0003':item})
        self.assertEqual(updates()[0]['kind'],'selected')
        advice = json.loads(self.pm('advise'))
        self.assertEqual(advice['library_candidates'][0]['consumers'],['c0002','c0003'])

    @patch.dict(os.environ, PM_SCHEDULER='adaptive',PM_ORDER_BY_CONTEXT='1')
    def test_worker_wakeup_once(self):
        path = self.work/'batch'
        native.atomic(path,{'c0001':fixture.candidate()})
        token = self.pm('submit',path)
        job = self.home/'jobs'/(token+'.json')
        native.atomic(job,dict(routing.load(job),waiting_for='build',retry_at=time.time()+120))
        schedule.notify(self.home,'build')
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda _:self.pm('worker','--once','--floor-gib','0'),range(3)))
        outcome = routing.load(job)
        self.assertEqual((outcome['state'],outcome['claims']),('accepted',1))

    def test_late_acceptance_has_no_credit(self):
        run = self.batch({'c0001':fixture.candidate()})
        with patch.dict(os.environ,PM_ACTIVE_UNTIL='1'):
            self.pm('accept',run,fail=True)
        self.assertFalse(routing.load(self.home/'selected.json'))
