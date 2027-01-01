"""Real file leases and simulated time for Resident routing, without a prover."""
from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from .test_capacity import held
from .work import health, manager, routing, schedule


class Clock:
    now = 1000.

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += seconds


class ResidentQueue(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.job = 'a'*64
        stack.enter_context(patch.dict(os.environ, PM_JOB=self.job, PM_SCHEDULER='baseline'))
        self.clock = stack.enter_context(patch.object(routing, 'time', Clock()))
        self.emit = stack.enter_context(patch.object(routing.tr, 'emit'))
        self.can_start_cold = routing.can_start_cold
        self.cold = stack.enter_context(patch.object(routing, 'can_start_cold', return_value=True))
        stack.enter_context(held(self.home/'manager.lock'))
        stack.enter_context(held(self.home/'service.lock'))
        self.folder = self.home/'generation1'
        self.folder.mkdir()
        self.publish(self.folder)
        self.roots = ['target']
        # A warm closure expensive enough to mask even a long overrun.
        self.requested = {str(i): 'v' for i in range(80)}
        self.requested['target'] = 'x'
        schedule.save(self.folder/'cost.json', dict(versions=self.requested, until=980))

    def publish(self, folder, name='service', **pinned):
        schedule.save(self.home/(name+'.json'), dict(path=str(folder), pinned=pinned))

    def route(self, auto=True):
        return routing.route(self.home, self.requested, self.roots, 5, auto)

    def deferred(self, reason='resident_queue'):
        with self.assertRaisesRegex(health.CapacityWait, '^'+reason+'$'), self.route():
            self.fail('unexpected dispatch')

    def test_overdue_small_job_can_ask_gate_for_idle_probe(self):
        self.requested = {'target':'x'}
        self.cold.return_value = False
        with held(self.folder/'client.lock'), patch.object(routing,'reclaimable_probe',return_value=True) as idle:
            self.deferred()
            idle.assert_not_called()
            self.clock.now += routing.RESIDENT_FALLBACK_S+1
            with self.route() as choice:
                self.assertIsNone(choice)
            idle.assert_called_once_with(self.home)

    def test_overrun_costs_only_while_locked(self):
        self.requested = {'target':'x'}
        with held(self.folder/'client.lock'), self.route() as choice:
            self.assertIsNone(choice)
        self.assertEqual(self.clock.now, 1000)
        self.cold.assert_called_once_with(1)
        schedule.save(self.folder/'cost.json', dict(until=2000))
        with self.route() as choice:
            self.assertEqual(choice[2], self.folder)
        self.cold.assert_called_once()
        self.assertEqual(routing.prediction({'until':2000}, {}, [], 1000)['wait_s'], 1000)

    def test_busy_age_spans_claims_but_never_overrides_capacity(self):
        self.requested = {'target':'x', **{str(i):'v' for i in range(20)}}
        gate = self.home/'gate'
        gate.mkdir()
        (gate/'slot-1.lock').write_text('18')
        (gate/'memory.current').write_text('0')
        (gate/'memory.stat').write_text('inactive_file 0')
        (gate/'memory.max').write_text(str(24*health.GIB))
        self.cold.side_effect = lambda size: self.can_start_cold(size, gate)
        admit = health.admit
        with held(self.folder/'client.lock'), held(gate/'slot-1.lock'), \
                patch.object(health, 'capacity', return_value=2), \
                patch.object(health, 'admit', side_effect=lambda *args: admit(*args, group=gate)):
            self.deferred()
            self.assertFalse(routing.demand_path(self.home, self.job).exists())
            self.assertIsNone(manager.next_demand(self.home, True))
            self.deferred()
            self.cold.assert_not_called()
            self.clock.now = 1090
            with held(gate/'slot-2.lock'):
                self.deferred()
            self.deferred()  # Free slot, but even a 7 GiB cold reservation cannot fit.
            self.cold.assert_called_with(len(self.requested))
            (gate/'memory.max').write_text(str(40*health.GIB))
            before = self.clock.now
            with self.route() as choice:
                self.assertIsNone(choice)
            self.assertEqual(self.clock.now, before)
            self.emit.assert_any_call('resident_fallback', target_ids=self.roots,
                                      waited_s=before-1000, checker_id=self.folder.name,
                                      reason='resident_queue')
            self.deferred()  # A dispatched job does not retain an old deadline.

    def test_startup_age_survives_manager_consuming_compatible_demand(self):
        self.requested = {'target':'x', '0':'v'}
        (self.home/'jobs').mkdir()
        schedule.save(self.home/'jobs'/(self.job+'.json'), dict(state='queued'))
        self.publish(self.folder, target='x')
        self.deferred('resident_startup')
        self.assertEqual(manager.next_demand(self.home, True),
                         {k:v for k,v in self.requested.items() if k != 'target'})
        self.clock.now += 90
        self.publish(self.folder)
        with held(self.folder/'client.lock'):
            self.assertIsNone(manager.next_demand(self.home, True))
            with self.route() as choice:
                self.assertIsNone(choice)
        self.assertEqual(self.clock.now, 1090)

    def test_released_lock_or_new_generation_reuses_resident(self):
        with held(self.folder/'client.lock'):
            self.deferred()
            self.clock.now += 90
        with self.route() as choice:
            self.assertEqual(choice[2], self.folder)
        with held(self.folder/'client.lock'):
            self.deferred()
            self.clock.now += 90
            replacement = self.home/'generation2'
            replacement.mkdir()
            self.publish(replacement)
            schedule.save(replacement/'cost.json', dict(versions=self.requested))
            with self.route() as choice:
                self.assertEqual(choice[2], replacement)
        self.cold.assert_not_called()

    def test_missing_forecast_still_has_a_deadline(self):
        self.requested = {'target':'x', '0':'v'}
        (self.folder/'cost.json').unlink()
        with held(self.folder/'client.lock'):
            self.deferred()
            self.clock.now = 1089
            self.deferred()  # No worker sleep while queued.
            self.assertEqual(self.clock.now, 1089)
            self.clock.now = 1090
            with self.route() as choice:
                self.assertIsNone(choice)
            self.assertAlmostEqual(self.clock.now, 1090, delta=.11)

    def test_aged_job_uses_compatible_idle_lane_without_aging_another_job(self):
        alternate = self.home/'idle'
        alternate.mkdir()
        self.publish(alternate, 'service-2')
        with held(self.folder/'client.lock'), held(self.home/'service-2.lock'):
            self.deferred()
            self.clock.now += 90
            with patch.dict(os.environ, PM_JOB='b'*64):
                self.deferred()
            with self.route() as choice:
                self.assertEqual(choice[2], alternate)
        self.cold.assert_not_called()

    def test_explicit_resident_and_build_never_bypass_leases(self):
        with held(self.folder/'client.lock'):
            self.deferred()
            self.clock.now += 900
            with self.assertRaises(subprocess.TimeoutExpired), self.route(auto=False):
                self.fail('explicit resident bypassed a busy lane')
            with held(self.home/'build.lock'):
                self.deferred()  # A mutex is not an eviction or waiting signal.
                with patch.object(schedule, 'admitted', return_value={'release':True}):
                    self.deferred('build')
        self.cold.assert_not_called()

    def test_large_busy_never_competes_with_compatible_resident(self):
        with held(self.folder/'client.lock'):
            self.deferred()
            self.clock.now += 3421
            self.deferred()
            self.assertEqual(self.clock.now, 4421)
        self.cold.assert_not_called()
        with self.route() as choice:
            self.assertEqual(choice[2], self.folder)

    def test_post_build_cold_grace_and_unavailable_resident(self):
        self.publish(self.folder, target='incompatible')
        self.deferred('resident_startup')
        self.clock.now += 3421
        schedule.save(self.home/'build-ended.json', dict(at=self.clock.now-5))
        self.deferred('resident_startup')
        self.clock.now += 294
        self.deferred('resident_startup')
        self.cold.assert_not_called()
        self.clock.now += 1
        with self.route() as choice:
            self.assertIsNone(choice)
        self.assertFalse(routing.demand_path(self.home, self.job).exists())
