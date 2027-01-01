"""Probe lifecycle tests. Only the Isabelle process is replaced in the staged runner."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from . import test_workflow as fixture
from .test_capacity import held
from .work import health, manager, probe_manager as probes, routing, schedule


class ProbeLeases(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.home = self.state/'refine'
        self.lane = self.state/'probe'
        self.home.mkdir()
        self.lane.mkdir()
        self.manager = probes.ProbeManager(self.home)
        for context in (patch.object(probes.tr, 'emit'), patch.dict(os.environ, PM_MANAGED_PROBE='1')):
            context.start()
            self.addCleanup(context.stop)

    def test_overdue_cold_only_reclaims_verified_idle_probe(self):
        for name in ('generation','managed'):
            (self.lane/name).write_text('g')
        def eligible():
            return routing.reclaimable_probe(self.home,self.state)
        stats = dict(probe_release_feasible=True,reserved_gib=32,limit_bytes=34*health.GIB)
        with held(self.lane/'server.lock'), patch.object(health,'capacity',return_value=4), \
                patch.object(health,'admit',return_value=(False,stats)):
            self.assertFalse(eligible())
            loaded = self.lane/'loaded'
            loaded.write_text('old')
            self.assertFalse(eligible())
            loaded.write_text('g')
            self.assertFalse(eligible())
            os.utime(loaded, (1,1))
            with held(self.lane/'waiting-client'):
                self.assertFalse(eligible())
            self.assertTrue(eligible())
            with held(self.lane/'lock'):
                self.assertFalse(eligible())
            with held(self.home/'probe-pressure.lock'):
                self.assertFalse(eligible())
            stats['probe_release_feasible'] = False
            self.assertFalse(eligible())
            self.assertFalse((self.lane/'stop').exists())

    def test_reclaim_rechecks_demand_and_cooldown_under_lock(self):
        lane = self.lane
        for name in ('generation','managed','loaded'):
            (lane/name).write_text('current')
        os.utime(lane/'loaded', (1,1))
        with held(lane/'server.lock'), held(self.home/'probe-idle-pressure.lock'):
            for kind in ('waiting','warming','slow'):
                with held(lane/(kind+'-client')):
                    self.manager.sample()
                    self.assertFalse((lane/'stop').exists())
            schedule.save(lane/'forecast.json', dict(generation='current',last_request=time.time()))
            self.manager.sample()
            self.assertFalse((lane/'stop').exists())
            with patch.object(time,'time',return_value=time.time()+31):
                self.manager.sample()
            self.assertEqual((lane/'stop').read_text(),'current')

    def test_managed_stop_requires_exact_generation_but_manual_touch_still_works(self):
        lane = self.lane
        (lane/'generation').write_text('current')
        with held(lane/'server.lock'):
            (lane/'stop').touch()
            self.assertFalse(health.live_probe(lane, 'current'))
            (lane/'managed').write_text('current')
            self.assertTrue(health.live_probe(lane, 'current'))
            (lane/'stop').write_text('prior')
            self.assertTrue(health.live_probe(lane, 'current'))
            self.assertFalse(probes.stop(lane, 'prior', 'rotation'))
            self.assertTrue(probes.stop(lane, 'current', 'rotation'))
            self.assertFalse(health.live_probe(lane, 'current'))

    def test_rotation_waits_for_live_demand_and_inflight_even_after_client_exit(self):
        lane = self.lane
        (lane/'generation').write_text('prewarmed')
        (lane/'managed').write_text('prewarmed')
        with held(lane/'server.lock'):
            schedule.save(lane/'rotate.json', dict(generation='stale'))
            self.manager.sample()
            self.assertFalse((lane/'stop').exists())
            probes.request_rotation(lane)
            for key in ('waiting', 'warming', 'slow'):
                with held(lane/(key+'-client')):
                    self.manager.sample()
                    self.assertFalse((lane/'stop').exists())
            with held(lane/'lock'):
                self.manager.sample()
                self.assertFalse((lane/'stop').exists())
            (lane/'request').touch()
            self.manager.sample()
            self.assertFalse((lane/'stop').exists())
            (lane/'request').unlink()
            self.manager.sample()
            self.assertTrue((lane/'stop').exists())
            self.assertFalse(self.manager.children)

    def test_no_start_without_live_demand_or_capacity(self):
        (self.lane/'waiting-stale').touch()
        with patch.object(probes.subprocess, 'Popen') as spawn, \
                patch.object(routing, 'pool', return_value=dict(can_probe=True)) as pool:
            self.manager.sample()
            spawn.assert_not_called()
            with held(self.lane/'waiting-real'):
                pool.return_value['can_probe'] = False
                self.manager.sample()
                pool.return_value['can_probe'] = True
                with held(self.home/'probe-pressure.lock'):
                    self.manager.sample()
                with patch.object(schedule, 'admitted', return_value={'release': True}):
                    self.manager.sample()
                with patch.object(health, 'paused', return_value=True):
                    self.manager.sample()
                spawn.assert_not_called()
                spawn.return_value.poll.return_value = None
                self.manager.sample()
                self.manager.sample()
                spawn.assert_called_once_with(['./pm', 'probe-server'])
                spawn.return_value.poll.return_value = 1
                spawn.return_value.returncode = 1
                self.manager.sample()
                self.assertEqual(spawn.call_count, 1)
                self.manager.retry.clear()
                self.manager.sample()
                self.assertEqual(spawn.call_count, 2)

    def test_supervisor_adopts_reconstructed_generation_and_leaves_manual_server_alone(self):
        lane = self.lane
        (lane/'generation').write_text('current')
        with held(lane/'server.lock'):
            with self.assertRaisesRegex(ValueError, 'No supervised'):
                probes.request_rotation(lane)
            with held(self.home/'probe-pressure.lock'):
                self.manager.sample()
            self.assertFalse((lane/'stop').exists())
            (lane/'managed').write_text('current')
            self.manager.sample()
            self.assertEqual(self.manager.seen[lane][0], 'current')
            with patch.object(time, 'time', return_value=time.time()+121):
                self.manager.sample()
            self.assertTrue((lane/'stop').exists())

    def test_expired_lease_cannot_dispatch_to_prior_ready_generation(self):
        lane = self.lane
        (lane/'loaded').write_text('old')
        (lane/'generation').write_text('new')
        with held(lane/'server.lock'), patch.object(schedule, 'remaining', return_value=0):
            with self.assertRaises(TimeoutError):
                probes.acquire(self.state, 'test', '1', [], 'S', lane, None)
        self.assertFalse(probes.waiting(self.state))
        self.assertFalse(health.locked(lane/'lock'))

    def test_single_slot_handoff_releases_only_verified_idle_resident(self):
        resident = self.home/'services/restored'
        resident.mkdir(parents=True)
        schedule.save(self.home/'service.json', dict(path=str(resident)))
        with held(self.home/'service.lock'):
            for verified, name in ((False, 'restored'), (True, 'other')):
                schedule.save(self.home/'reconstruction-clock.json', dict(verified=verified, resident=name))
                manager.release_reconstructed_slot(self.home)
                self.assertFalse((resident/'stop').exists())
            schedule.save(self.home/'reconstruction-clock.json', dict(verified=True, resident='restored'))
            with held(resident/'client.lock'):
                manager.release_reconstructed_slot(self.home)
                self.assertFalse((resident/'stop').exists())
            manager.release_reconstructed_slot(self.home)
            self.assertTrue((resident/'stop').exists())


class ProbeProcesses(unittest.TestCase):
    def setUp(self):
        fixture.Workflow.setUp(self)
        self.home = self.work/'state/refine'
        self.lane = self.work/'state/probe'
        self.gate = self.base/'gate'
        self.gate.mkdir()
        self.gate_cmd = self.stage/'task/bin/native-gate'
        # Redirect the staged container's absolute paths, including the shared
        # admission locks, to an isolated one-slot fixture.
        for path in (self.gate_cmd, self.work/'health.py', self.work/'routing.py', self.work/'native.py'):
            code = path.read_text().replace('/run/native-gate', str(self.gate))
            code = code.replace('/sys/fs/cgroup', str(self.base/'cgroup'))
            code = code.replace('/work', str(self.work)).replace('/task/benchmark.json', str(self.stage/'task/benchmark.json'))
            path.write_text(code)
        tool = self.base/'isabelle'
        tool.write_text(f'#!/bin/sh\nexec {self.gate_cmd} 1 {sys.executable} {self.base}/server.py\n')
        (self.base/'server.py').write_text("""
import os
from pathlib import Path
import time
while Path('delayed').exists():
    time.sleep(.01)
Path('loaded').write_text(os.environ['PM_CHECKER'])
print('PROBE_READY', flush=True)
request = Path('request')
while not Path('stop').exists() or Path('stop').read_text() != os.environ['PM_CHECKER']:
    if not request.exists():
        time.sleep(.01)
        continue
    data = request.read_text()
    run = data[:32]
    print('PROBE_START', run, flush=True)
    if data.endswith('crash'):
        raise SystemExit(137)
    while Path('busy').exists():
        time.sleep(.01)
    print('PROBE_FINISHED')
    request.unlink()
    print('PROBE_DONE', run, flush=True)
""")
        self.env = dict(os.environ, PM_MANAGED_PROBE='1', PM_NATIVE_SLOTS='1',
                        PM_AGENT='main', PM_ACTIVE_UNTIL=str(time.monotonic()+60),
                        PATH=str(self.base)+':'+os.environ['PATH'])
        self.manager = subprocess.Popen([sys.executable, '-B', 'manager.py'], cwd=self.work,
                                        env=dict(self.env, PM_AGENT='checker-manager'), start_new_session=True)
        self.addCleanup(self.cleanup_manager)
        self.until(lambda: health.locked(self.home/'probe-manager.lock'))
        self.assertFalse(health.locked(self.home/'manager.lock'))

    def cleanup_manager(self):
        if self.manager.poll() is None:
            os.killpg(self.manager.pid, signal.SIGTERM)
            self.manager.wait(timeout=5)

    def until(self, test):
        end = time.monotonic()+10
        while not test():
            self.assertIsNone(self.manager.poll())
            if time.monotonic() >= end:
                self.fail('Timed out waiting for the staged service')
            time.sleep(.02)

    def probe(self, body, *flags):
        command = ['./pm', 'probe', '--raw', *flags]
        child = subprocess.Popen(command, cwd=self.work, env=self.env, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(child.__exit__, None, None, None)
        self.addCleanup(child.kill)
        child.stdin.write(body)
        child.stdin.close()
        return child

    def success(self, child):
        self.assertEqual(child.wait(timeout=12), 0, child.stderr.read())
        self.assertIn(' finished ', child.stdout.read())

    def events(self, kind):
        rows = (self.work/'state/timeline.jsonl').read_text().splitlines()
        return [row for row in map(json.loads, rows) if row['event_type']==kind]

    def test_choice_ready_rotation_and_crash_recovery(self):
        denied = subprocess.run(['./pm', 'probe-server'], cwd=self.work, env=self.env,
                                capture_output=True, text=True, timeout=3)
        self.assertEqual(denied.returncode, 2)
        self.assertFalse(health.locked(self.lane/'server.lock'))
        (self.lane/'delayed').touch()
        first = self.probe('a')
        self.until(lambda: routing.generation(self.lane))
        generation = routing.generation(self.lane)
        self.until(lambda: (self.lane/'server.log').exists())
        time.sleep(.2)
        self.assertFalse((self.lane/'request').exists())
        (self.lane/'delayed').unlink()
        self.success(first)
        (self.lane/'stop').touch()
        self.success(self.probe('after unscoped stop'))
        self.assertEqual(routing.generation(self.lane), generation)
        subprocess.run(['./pm', 'probe', '--rotate'], cwd=self.work, env=self.env,
                       stdout=subprocess.PIPE, check=True, timeout=3)
        self.until(lambda: not health.locked(self.lane/'server.lock'))
        self.success(self.probe('b', '--long'))
        self.assertNotEqual(generation, routing.generation(self.lane))
        crashed = self.probe('crash')
        self.assertEqual(crashed.wait(timeout=5), 2)
        self.success(self.probe('new'))
        self.assertEqual([row['status'] for row in self.events('probe_finished')],
                         ['finished', 'finished', 'finished', 'service_lost', 'finished'])
        self.assertEqual(len(list(self.lane.glob('abandoned.*'))), 1)
        self.assertEqual(len(self.events('managed_probe_start')), 3)
        self.assertEqual(len(self.events('probe_started')), 5)
        self.assertFalse((self.work/'state/probe-long').exists())

    def test_cold_racing_probe_startup_does_not_block_dispatch(self):
        (self.lane/'delayed').touch()
        first = self.probe('first')
        self.until(lambda: health.locked(self.gate/'slot-1.lock'))
        with held(self.home/'service.lock'), held(self.gate/'slot-2.lock'):
            with subprocess.Popen([self.gate_cmd,'2',sys.executable,'-c','pass'],
                                  env=dict(self.env, PM_SERVICE='cold', PM_HEAP_MB='3000',
                                           PM_JOB='a'*64), cwd=self.work) as cold:
                try:
                    self.until(lambda: health.locked(self.home/'probe-idle-pressure.lock'))
                    time.sleep(.7)
                    self.assertFalse((self.lane/'stop').exists())
                    (self.lane/'delayed').unlink()
                    self.success(first)
                    self.success(self.probe('second'))
                    self.assertFalse(self.events('managed_probe_stop'))
                finally:
                    cold.terminate()
        self.assertFalse(health.locked(self.home/'probe-idle-pressure.lock'))

    def test_one_slot_cold_check_drains_after_inflight_and_waiter_recovers(self):
        (self.lane/'busy').touch()
        first = self.probe('first')
        self.until(lambda: (self.lane/'request').exists())
        with subprocess.Popen([self.gate_cmd, '1', sys.executable, '-c', 'import time; time.sleep(.3)'],
                              env=dict(self.env, PM_SERVICE='cold', PM_HEAP_MB='3000'), cwd=self.work) as cold:
            self.until(lambda: health.locked(self.home/'probe-pressure.lock'))
            second = self.probe('second')
            self.until(lambda: probes.waiting(self.home.parent))
            self.assertFalse((self.lane/'stop').exists())
            (self.lane/'busy').unlink()
            self.success(first)
            self.assertEqual(cold.wait(timeout=5), 0)
            self.success(second)
        self.assertEqual([row['service'] for row in self.events('gate_acquired')], ['probe','cold','probe'])
        self.assertEqual([row['reason'] for row in self.events('managed_probe_stop')], ['capacity'])
        self.assertEqual([row['status'] for row in self.events('probe_finished')], ['finished', 'finished'])
