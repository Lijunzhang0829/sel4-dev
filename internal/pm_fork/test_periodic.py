"""Finite periodic checkpoint controller tests. No external services."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from . import periodic as ctl


class PeriodicTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.stage = root/"stage"
        self.vault = root/"vault"
        self.cp = dict(run_id="run", invocations=2, consumed_seconds=50, budget_seconds=600,
                       thread_id="thread", benchmark_sha256="hash")
        (self.stage/"log").mkdir(parents=True)
        self.write("resume", **self.cp)
        self.run = dict(container_id="a"*64, container="stage", image="image",
                        source_container="b"*64, remaining_seconds=550)
        self.status = dict(run_id="run", budget_seconds=600, invocation=3,
                           segment_budget_seconds=450, status="running", remaining_seconds=425)

    def write(self, key, **value):
        (self.stage/"log"/(key+".json")).write_text(json.dumps(value))

    @patch("internal.pm_fork.periodic.launch")
    def test_only_plan_by_default(self, launch):
        launch.return_value = dict(action="plan")
        self.assertEqual(ctl.periodic(self.stage, self.vault, interval=30)["action"], "plan")
        launch.assert_called_once_with(self.stage)
        self.assertFalse(self.vault.exists())
        for args in (dict(count=0), dict(interval=0), dict(live=True), dict(auth_file="secret")):
            with self.assertRaises(ValueError):
                ctl.periodic(self.stage, self.vault, **dict({"interval": 30}, **args))

    def test_charge_rebuild_once_but_pause_only_on_active_clock(self):
        self.assertFalse(ctl._due(dict(status="rebuilding"), self.cp, 20))
        self.assertFalse(ctl._due(self.status, self.cp, 30))
        self.assertTrue(ctl._due(self.status, self.cp, 25))
        self.assertFalse(ctl._due(dict(self.status, remaining_seconds=0), self.cp, 20))
        with self.assertRaisesRegex(ValueError, "supervisor"):
            ctl._due(dict(self.status, run_id="other"), self.cp, 20)

    @patch("internal.pm_fork.periodic.subprocess.check_output")
    def test_require_internal_id_and_labels(self, docker):
        labels = {"pm.internal-fork": "1", "pm.fork-source": self.run["source_container"]}
        meta = dict(Id="a"*64, Image="image", Name="/stage",
                    Config=dict(Labels=labels), State=dict(Status="running"))
        for data in (dict(meta, Name="/other"), dict(meta, Id="b"*64), dict(meta, Config={"Labels": {}})):
            docker.return_value = json.dumps([data])
            with self.assertRaises(ValueError):
                ctl._state(self.run)
        docker.return_value = json.dumps([meta])
        self.assertEqual(ctl._state(self.run), meta["State"])
        self.assertEqual(docker.call_args.args[0][-1], "a"*64)

    @patch("internal.pm_fork.periodic.time.sleep")
    @patch("internal.pm_fork.periodic.subprocess.check_output")
    @patch("internal.pm_fork.periodic._state")
    def test_signal_once_then_wait_for_archive(self, state, docker, sleep):
        state.side_effect = [{"Status": "running"}]*2 + [{"Status": "exited", "ExitCode": 0}]
        self.write("status", **self.status)
        self.write("result", run_id="run", budget_seconds=600, status="paused", remaining_seconds=415)
        docker.return_value = "requested"
        result, requested = ctl._monitor(self.stage, self.run, self.cp, 25)
        self.assertEqual(result["status"], "paused")
        self.assertTrue(requested)
        self.assertEqual(docker.call_count, 1)
        self.assertEqual(docker.call_args.args[0][0:3], ["docker", "exec", "a"*64])
        compile(ctl._PAUSE, "pause", "exec")

    @patch("os.kill")
    @patch("pathlib.Path.read_bytes")
    def test_signal_guard_refuses_reconstruction_process(self, read, kill):
        read.return_value = b"python3\0-I\0-B\0/task/prewarm/start.py\0"
        with self.assertRaisesRegex(SystemExit, "supervisor"):
            exec(ctl._PAUSE, {})
        kill.assert_not_called()

    @patch("os.kill")
    @patch("pathlib.Path.read_bytes")
    def test_signal_guard_checks_campaign(self, read, kill):
        read.side_effect = [b"python3\0-B\0/task/agent_harness_campaign.py\0",
                            json.dumps(self.status).encode()]
        with patch("sys.argv", ["-c", "other"]), self.assertRaisesRegex(SystemExit, "identity"):
            exec(ctl._PAUSE, {})
        kill.assert_not_called()

    @patch("os.kill")
    @patch("pathlib.Path.read_text", return_value="SigCgt:\t0000000000000000")
    @patch("pathlib.Path.read_bytes")
    def test_signal_guard_requires_pause_handler(self, read, process, kill):
        read.side_effect = [b"python3\0-B\0/task/agent_harness_campaign.py\0",
                            json.dumps(self.status).encode()]
        with patch("sys.argv", ["-c", "run"]), self.assertRaisesRegex(SystemExit, "handling"):
            exec(ctl._PAUSE, {})
        kill.assert_not_called()

    @patch("internal.pm_fork.snapshot.fork")
    @patch("internal.pm_fork.snapshot.capture")
    @patch("internal.pm_fork.periodic._monitor")
    @patch("internal.pm_fork.periodic.launch")
    def test_two_stops_do_not_issue_a_third_launch(self, launch, monitor, capture, fork):
        launch.side_effect = [{}, self.run, self.run]
        monitor.side_effect = [(dict(status="paused", budget_seconds=600, remaining_seconds=t,
                                     selected_targets=1), True) for t in (500, 410)]
        capture.side_effect = [dict(snapshot="s1"), dict(snapshot="s2")]

        def stage_next(vault, key, stage, *, context):
            (stage/"log").mkdir(parents=True)
            (stage/"log/resume.json").write_text(json.dumps(dict(
                self.cp, consumed_seconds=100, internal_snapshot=key)))

        fork.side_effect = stage_next
        report = ctl.periodic(self.stage, self.vault, interval=25, count=2,
                              live=True, auth_file="fake")
        self.assertEqual(report["snapshot"], "s2")
        self.assertEqual(launch.call_count, 3)  # One plan, two launches.
        fork.assert_called_once_with(self.vault, "s1", self.stage.with_name("stage-s002"), context="full")
        entries = [json.loads(line) for line in Path(report["journal"]).read_text().splitlines()]
        self.assertEqual(entries[-1]["parent_snapshot"], "s1")
        self.assertEqual(entries[-1]["snapshot"], "s2")

    @patch("internal.pm_fork.snapshot.capture")
    @patch("internal.pm_fork.periodic._monitor")
    @patch("internal.pm_fork.periodic.launch")
    def test_natural_completion_ends_chain(self, launch, monitor, capture):
        launch.side_effect = [{}, self.run]
        capture.return_value = {"snapshot": "final"}
        monitor.return_value = (dict(status="budget_exhausted", budget_seconds=600,
                                     remaining_seconds=0, selected_targets=6), False)
        report = ctl.periodic(self.stage, self.vault, interval=25, count=3,
                              live=True, auth_file="fake")
        self.assertEqual(report["segments"], 1)
        capture.assert_called_once_with(self.stage, self.vault)


if __name__ == "__main__":
    unittest.main()
