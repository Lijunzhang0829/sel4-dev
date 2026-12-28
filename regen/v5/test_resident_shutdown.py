"""Offline lifecycle tests with the staged CLI, manager and native-gate."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

from . import test_workflow as fixture
from .work import health, native, routing


# Model a JVM waiting for an independent bash_process session. Pass the gate
# lease down as well, so killing either wrapper alone cannot free the slot.
JVM = """\
import os, signal, subprocess, sys, time
from pathlib import Path

folder = Path.cwd().parent
root = Path(__file__).parent
mode = (root/'mode').read_text()
if mode == 'crash_once':
    (root/'mode').write_text('idle')
    sys.exit(137)
if sys.argv[1] == 'ml':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    (folder/'ml.pid').write_text(str(os.getpid()))
    if mode != 'starting':
        print('RESIDENT_READY', flush=True)
    while not (root/'abort').exists():
        if mode == 'idle' and (folder/'stop').exists():
            (folder/'cooperative').touch()
            break
        time.sleep(.025)
else:
    if mode == 'busy':
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen([sys.executable, __file__, 'ml'],
                             start_new_session=True, close_fds=False)
    sys.exit(child.wait())
"""


class ResidentShutdown(unittest.TestCase):
    def setUp(self):
        fixture.Workflow.setUp(self)
        self.home = self.work/'state/refine'
        self.gate = self.base/'gate'
        self.gate.mkdir()
        self.env = dict(os.environ, PM_SCHEDULER='adaptive', PM_NATIVE_SLOTS='2',
                        PM_MANAGED_PROBE='0', PM_CHECKER_POLICY='choice',
                        PATH=str(self.base)+':'+os.environ['PATH'])
        cli = self.work/'native.py'
        cli.write_text(cli.read_text().replace('/task/benchmark.json', str(self.stage/'task/benchmark.json')))
        gate = self.stage/'task/bin/native-gate'
        gate.write_text(gate.read_text().replace('/work', str(self.work))
                        .replace('/run/native-gate', str(self.gate))
                        .replace('admit(folder, slots, requested)', 'admit(folder, slots, requested, folder)'))
        (self.base/'jvm.py').write_text(JVM)
        (self.base/'isabelle').write_text(
            f'#!/bin/sh\nexec "{gate}" 2 "{sys.executable}" "{self.base}/jvm.py" "$@"\n')
        self.processes = []
        self.addCleanup(self.shutdown)

    def spawn(self, *args):
        proc = subprocess.Popen([sys.executable, *args], cwd=self.work, env=self.env,
                                stdout=subprocess.DEVNULL)
        self.processes.append(proc)
        return proc

    def shutdown(self):
        (self.base/'abort').touch()
        for proc in self.processes:
            if proc.args[1] == 'manager.py':
                proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)

    def until(self, condition, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if result := condition():
                return result
            time.sleep(.05)
        self.fail(f'Timed out awaiting {condition}, processes: {[p.poll() for p in self.processes]}')

    def service(self, lane=1):
        endpoint = self.home/('service.json' if lane == 1 else f'service-{lane}.json')
        return Path(self.until(lambda: routing.load(endpoint))['path'])

    def test_adopted_busy_resident_reaped_and_rebuilt_on_demand(self):
        (self.base/'mode').write_text('busy')
        owner = self.spawn('native.py', 'serve')
        old = self.service()
        ml = int((old/'ml.pid').read_text())
        self.assertEqual(os.getsid(ml), ml)
        (self.base/'mode').write_text('idle')
        peer = self.spawn('native.py', 'serve', '--lane', '2')
        other = self.service(2)
        self.assertTrue(all(health.locked(self.gate/f'slot-{i}.lock') for i in (1, 2)))

        # The prewarm owner remains alive during handoff. A pending request
        # with a free client lock must cause the manager to drain it.
        (self.home/'reconstruction-clock.json').write_text(json.dumps(dict(verified=True, resident=old.name)))
        (old/'pending').touch()
        manager = self.spawn('manager.py')
        self.until((old/'stop').exists)
        self.assertEqual(owner.wait(timeout=10), 0)
        receipt = routing.load(old/'exit.json')
        self.assertTrue(receipt['stop_requested'])
        self.assertEqual(receipt['returncode'], -9)
        self.assertFalse(Path(f'/proc/{ml}').exists())
        self.assertFalse(health.locked(self.gate/'slot-1.lock'))
        self.assertTrue((self.home/'wake-gate.json').exists())
        self.assertFalse(health.locked(self.home/'service.lock'))
        self.assertFalse((self.home/'service.json').exists())
        self.assertTrue(health.locked(self.gate/'slot-2.lock'))
        self.assertIsNone(peer.poll())

        token = 'b'*64
        (self.home/'jobs').mkdir()
        (self.home/'jobs'/(token+'.json')).write_text('{"state":"queued"}')
        (self.home/'resident-demands').mkdir()
        demand = routing.demand_path(self.home, token)
        native.atomic(demand, dict(job=token, providers={}, roots=['c0001'], first=time.time()))
        new = self.service()
        new_pid = routing.load(self.home/'service.json')['pid']
        self.assertNotEqual(new, old)
        self.assertTrue(health.locked(self.gate/'slot-1.lock'))
        self.until(lambda: not demand.exists())
        (new/'stop').touch()
        (other/'stop').touch()
        self.assertEqual(peer.wait(timeout=5), 0)
        self.until(lambda: not Path(f'/proc/{new_pid}').exists())
        self.assertIsNone(manager.poll())
        for folder in (new, other):
            self.assertTrue((folder/'cooperative').exists())
            self.assertEqual(routing.load(folder/'exit.json')['returncode'], 0)

    def test_unrequested_exit_still_retries(self):
        (self.base/'mode').write_text('crash_once')
        owner = self.spawn('native.py', 'serve')
        current = self.service()
        receipts = list((self.home/'services').glob('*/exit.json'))
        self.assertEqual(len(receipts), 1)
        failure = routing.load(receipts[0])
        self.assertEqual(failure['returncode'], 137)
        self.assertFalse(failure['stop_requested'])
        (current/'stop').touch()
        self.assertEqual(owner.wait(timeout=5), 0)
        self.assertEqual(routing.load(current/'exit.json')['returncode'], 0)

    def test_stop_before_ready_with_early_jvm_exit(self):
        (self.base/'mode').write_text('starting')
        owner = self.spawn('native.py', 'serve')
        pid = self.until(lambda: next((self.home/'services').glob('*/ml.pid'), None))
        (pid.parent/'stop').touch()
        self.assertEqual(owner.wait(timeout=10), 0)
        self.assertEqual(routing.load(pid.parent/'exit.json')['returncode'], 143)
        self.assertFalse(Path('/proc', pid.read_text()).exists())
        self.assertFalse(health.locked(self.gate/'slot-1.lock'))
        self.assertFalse(health.locked(self.home/'service.lock'))
        self.assertFalse((self.home/'service.json').exists())
