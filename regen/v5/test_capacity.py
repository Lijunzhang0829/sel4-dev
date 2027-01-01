"""Regression tests for resource deferral, cache admission and model restarts."""
from contextlib import contextmanager
import fcntl
import json
import os
import unittest
from unittest.mock import patch

from . import test_workflow as fixture
from .work import health, manager, native, routing


@contextmanager
def held(path):
    with path.open('a') as guard:
        fcntl.flock(guard,fcntl.LOCK_EX)
        yield


class Capacity(unittest.TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm

    def batch(self,*flags):
        proposal = self.work/'batch'
        native.atomic(proposal,{'c0001':fixture.candidate()})
        return self.pm('submit',proposal,*flags)

    def claim(self, token):
        path = self.home/'jobs'/(token+'.json')
        job = json.loads(path.read_bytes())
        native.atomic(path,dict(job,retry_at=0))
        self.pm('worker','--once','--floor-gib','0')
        return json.loads(path.read_bytes())

    def test_supervised_worker_reclaims_stale_job_and_excludes_duplicate(self):
        token = self.batch('--auto')
        path = self.home/'jobs'/(token+'.json')
        native.atomic(path,dict(json.loads(path.read_bytes()),state='running',execution_id='old'))
        with patch.dict(os.environ, PM_QUEUE_WORKERS='2'):
            self.pm('worker','--once',fail=True)
            with patch.dict(os.environ, PM_QUEUE_INDEX='0'):
                with held(self.home/'queue-worker-0.lock'):
                    self.pm('worker','--once',fail=True)
                self.assertEqual(self.claim(token)['state'],'accepted')
        events = list(map(json.loads,(self.home.parent/'timeline.jsonl').read_text().splitlines()))
        self.assertEqual(sum(e['event_type']=='job_abandoned' for e in events),1)
        self.assertEqual(sum(e['event_type']=='queue_worker_ready' for e in events),1)

    def test_supervised_worker_liveness(self):
        from unittest.mock import Mock
        import sys
        with patch.dict(os.environ, CAMPAIGN_ID='test', CAMPAIGN_SECONDS='300'), patch.object(
                sys, 'path', [str(self.stage/'tooling'), *sys.path]):
            from regen.v5.task import agent_harness_campaign as app
        env = dict(PM_ACTIVE_UNTIL='999999999999', PM_INVOCATION='run')
        workers = [None,None,None]
        log = Mock()
        with patch.object(app.subprocess,'Popen',side_effect=lambda *a,**kw: Mock()) as spawn:
            app.ensure_queue_workers(workers,env,log)
            self.assertEqual([c.kwargs['env']['PM_QUEUE_INDEX'] for c in spawn.call_args_list],['0','1','2'])
            for child in workers:
                child.poll.return_value = None
            app.ensure_queue_workers(workers,env,log)
            self.assertEqual(spawn.call_count,3)
            workers[1].poll.return_value = 1
            app.ensure_queue_workers(workers,env,log)
            self.assertEqual(spawn.call_count,4)
            self.assertEqual(spawn.call_args.kwargs['env']['PM_QUEUE_INDEX'],'1')
            app.ensure_queue_workers(workers,dict(env,PM_ACTIVE_UNTIL='0'),log)
            self.assertEqual(spawn.call_count,4)

    def test_four_deferrals_then_one_real_attempt(self):
        token = self.batch()
        tool = self.base/'isabelle'
        tool.write_text('#!/bin/sh\nexit 75\n')
        for i in range(4):
            job = self.claim(token)
            self.assertEqual((job['state'],job['attempts'],job['admission_waits']),('queued',0,i+1))
            self.assertFalse((self.home/'selected.json').exists())
        tool.write_text('#!/bin/sh\necho HARNESS_COMPLETE\n')
        job = self.claim(token)
        self.assertEqual((job['state'],job['attempts']),('accepted',1))
        self.assertNotIn('waiting_for',job)

    def test_request_before_service_ready(self):
        token = self.batch('--auto')
        with held(self.home/'manager.lock'), held(self.home/'service.lock'):
            job = self.claim(token)
            self.assertEqual((job['waiting_for'],job['attempts']),('resident_startup',0))
            self.assertEqual(routing.load(routing.demand_path(self.home,token))['roots'],['c0001'])
        self.assertEqual(self.claim(token)['state'],'accepted')

    def test_deferral_does_not_render_or_publish_sources(self):
        token = self.batch('--auto')
        with held(self.home/'manager.lock'):
            job = self.claim(token)
            root = self.home/'runs'/job['run']
            self.assertFalse((root/'repo').exists())
            self.assertFalse((root/'manifest.json').exists())
            self.assertFalse(routing.load(root/'result.json')['sources_prepared'])
        self.assertEqual(self.claim(token)['state'],'accepted')

    def test_preflight_blocks_once_without_claim_and_build_release_wakes(self):
        from .work import schedule
        token = self.batch()
        path = self.home/'jobs'/(token+'.json')
        lease = self.home/('build-'+'a'*32+'.lease')
        with held(self.home/'build.lock'), held(lease):
            native.atomic(self.home/'build_admitted.json',dict(generation='a'*32, release=True))
            for _ in range(2):
                self.pm('worker','--once','--floor-gib','0')
            job = routing.load(path)
            self.assertEqual(job["waiting_for"], "build")
            self.assertEqual(job.get("claims",0),0)
            self.assertFalse(list((self.home/'runs').glob('*/repo')))
        schedule.notify(self.home,'build')
        self.pm('worker','--once','--floor-gib','0')
        self.assertEqual(routing.load(path)["state"], "accepted")
        records = list(map(json.loads,(self.work/'state/timeline.jsonl').read_bytes().splitlines()))
        self.assertEqual(sum(r['event_type']=='job_preflight_wait' for r in records),1)

    def test_partial_build_disabled_by_default_and_manual_opt_in(self):
        job = self.claim(self.batch())
        self.assertEqual(job['state'],'accepted')
        with patch.dict(os.environ,PM_BUILD_PHASE='generation',PM_PERIODIC_BUILD='0'):
            self.assertIn('periodic_disabled',self.pm('build','--periodic'))
            self.assertIn('supervisor_validation',self.pm('build'))
            self.assertFalse((self.home/'built').exists())
        with patch.dict(os.environ,PM_BUILD_PHASE='generation',PM_PERIODIC_BUILD='1'):
            self.assertIn('passed',self.pm('build','--periodic'))

    def test_large_auto_check_waits_for_build(self):
        self.home.mkdir(parents=True,exist_ok=True)
        with patch.dict(os.environ,PM_JOB='check'), patch.object(routing.tr,'emit'), \
             held(self.home/'manager.lock'), patch('regen.v5.work.schedule.admitted',return_value={'release':True}):
            with self.assertRaisesRegex(health.CapacityWait,'build'):
                with routing.route(self.home,{str(i):'x' for i in range(30)},['0'],1,True):
                    self.fail('large cold fallback while building')

    def test_stop_must_acquire_client_lock(self):
        d=self.home/'services/instance'
        d.mkdir(parents=True)
        native.atomic(self.home/'service.json',dict(path=str(d)))
        with held(self.home/'service.lock'):
            with held(d/'client.lock'):
                manager.stop_idle(self.home)
                self.assertFalse((d/'stop').exists())
            manager.stop_idle(self.home)
            self.assertTrue((d/'stop').exists())

    def test_ancestor_and_history(self):
        parents={'a':[],'b':['a'],'c':[]}
        current={'a':'2','b':'3','c':'4'}
        history=[dict(current,a='1')]*3
        self.assertEqual(manager.recommend(history,current,parents,3),['c'])
        self.assertEqual(manager.recommend([current]*3,current,parents,3),['a','b','c'])

    def test_budget_34g_two_probes_and_resident(self):
        gate=self.base/'gate'
        gate.mkdir()
        (gate/'memory.max').write_text(str(34*health.GIB))
        (gate/'memory.current').write_text(str(12*health.GIB))
        (gate/'memory.stat').write_text('inactive_file 0')
        for i,n in enumerate((18,7,7),1):
            (gate/f'slot-{i}.lock').write_text(str(n))
        with held(gate/'slot-1.lock'), held(gate/'slot-2.lock'):
            self.assertTrue(health.admit(gate,4,7,gate)[0])
            self.assertFalse(health.admit(gate,4,18,gate)[0])
            self.assertFalse(health.admit(gate,4,18,gate)[1]['probe_release_feasible'])
            with held(gate/'slot-3.lock'):
                self.assertFalse(health.admit(gate,4,7,gate)[0])
                self.assertTrue(health.admit(gate,4,7,gate)[1]['probe_release_feasible'])
        self.assertTrue(health.admit(gate,4,18,gate)[0])

    def test_periodic_does_not_replace_final(self):
        token=self.batch()
        self.claim(token)
        self.pm('build')
        self.assertIn('Deferred partial',self.pm('build','--periodic'))
        self.assertNotIn('Deferred',self.pm('build'))

    def test_release_only_excess_idle_probe(self):
        from contextlib import ExitStack
        with ExitStack() as stack:
            for name in ("probe","probe-2","probe-3"):
                lane = self.base/name
                lane.mkdir()
                (lane/"generation").write_text(name)
                stack.enter_context(held(lane/"server.lock"))
            def release():
                return health.release_excess_probe(self.base,4,34*health.GIB,18)
            with held(self.base/"probe-3/lock"):
                self.assertEqual(release(),"probe-2")
                self.assertIsNone(release())
            self.assertIsNone(release())
            self.assertFalse((self.base/"probe/stop").exists())

    def test_only_trusted_checker_tree_survives_restart(self):
        import subprocess
        import sys
        with patch.dict(os.environ,CAMPAIGN_ID="test",CAMPAIGN_SECONDS="300"), patch.object(
                sys,"path",[str(self.stage/"tooling"),*sys.path]):
            from regen.v5.task import agent_harness_campaign as app
        with subprocess.Popen(["sleep","5"]) as other:
            try:
                self.assertFalse(app.managed_descendant(self.base/str(os.getpid()),other))
                self.assertTrue(app.managed_descendant(self.base/str(other.pid),other))
            finally:
                other.terminate()
