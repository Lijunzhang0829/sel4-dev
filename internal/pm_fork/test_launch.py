import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from .launch import ASSETS, launch, plan


class LaunchTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        base = Path(sandbox.name).resolve()
        self.stage = base/"trial"
        for sub in ("task/prewarm", "log", "work", "tooling", "agent-home/.codex"):
            (self.stage/sub).mkdir(parents=True)
        (self.stage/"task/prewarm/start.py").touch()
        self.auth = base/"auth.json"
        self.auth.write_text("fake-auth")
        self.cp = dict(previous_container="a"*64, run_id="experiment", container="trial",
                       arm="proofmason", consumed_seconds=60, budget_seconds=900,
                       agent_threads=6, native_slots=4, checker_policy="choice",
                       tools={}, verified_targets=32)
        (self.stage/"log/resume.json").write_text(json.dumps(self.cp))
        uid = self.stage.stat().st_uid
        if not uid:
            self.skipTest("v5 requires a non-root workspace owner")
        self.source = dict(
            Id=self.cp["previous_container"], Name="/source", Image="sha256:" + "b"*64,
            HostConfig=dict(NetworkMode="host", Memory=2**34, NanoCpus=16_000_000_000),
            Config=dict(Env=["CAMPAIGN_ID=experiment", "PM_SCHEDULER=adaptive",
                             "PM_NATIVE_SLOTS=auto", f"HARNESS_UID={uid}", "HARNESS_GID=1000",
                             "SECRET=never", "https_proxy=do-not-log"]),
            Mounts=[dict(Destination=dest, Type="bind", Source=str(base/dest[1:]), RW=False)
                    for dest in ASSETS])
        for asset in self.source["Mounts"]:
            Path(asset["Source"]).mkdir(parents=True)
        self.source["Mounts"].append(dict(Destination="/work", Source=str(base/"old"), RW=True))

    @patch("internal.pm_fork.launch.subprocess.check_output")
    def test_default_only_inspects(self, docker):
        docker.return_value = json.dumps([self.source])
        report = launch(self.stage)
        self.assertEqual(report["action"], "plan")
        self.assertEqual(docker.call_count, 1)
        self.assertEqual(docker.call_args.args[0][:2], ["docker", "inspect"])
        self.assertNotIn("do-not-log", str(report))
        self.assertNotIn("SECRET", str(report))

    def test_require_explicit_live_and_auth(self):
        for opts in ({"live": True}, {"auth_file": self.auth},
                     {"prewarm": True, "live": True, "auth_file": self.auth}):
            with self.assertRaises(ValueError):
                launch(self.stage, **opts)

    def test_isolate_assets_and_auth(self):
        cmd, env = plan(self.stage, self.cp, self.source, "trial", auth_file=self.auth)
        self.assertEqual(env["PM_NATIVE_SLOTS"], "4")
        self.assertEqual(env["PM_SCHEDULER"], "adaptive")
        self.assertEqual(env["CAMPAIGN_SECONDS"], "900")
        self.assertNotIn("SECRET", env)
        self.assertNotIn("do-not-log", str(cmd))
        mounts = [arg for arg in cmd if arg.startswith("type=bind")]
        self.assertEqual(len(mounts), len(ASSETS)+6)
        self.assertEqual({m.split("dst=")[1] for m in mounts if not m.endswith(",readonly")},
                         {"/log", "/work", "/agent-home"})
        self.assertNotIn(str(self.stage.parent/"old"), str(cmd))
        self.assertIn("dst=/agent-home/.codex/auth.json,readonly", str(cmd))

    def test_current_engine_retires_legacy_env_and_rejects_stale_branches(self):
        self.source["Config"]["Env"].extend(["PM_KNOWLEDGE_DEMAND=1", "PM_REPOSITORY_RANKING=1"])
        cp = dict(self.cp, internal_engine="current")
        _, env = plan(self.stage, cp, self.source, "trial", prewarm=True)
        self.assertNotIn("PM_KNOWLEDGE_DEMAND", env)
        self.assertNotIn("PM_REPOSITORY_RANKING", env)
        _, frozen = plan(self.stage, dict(cp, internal_engine="frozen"), self.source, "trial", prewarm=True)
        self.assertEqual(frozen["PM_KNOWLEDGE_DEMAND"], "1")
        with self.assertRaisesRegex(ValueError, "Restage"):
            plan(self.stage, dict(cp, scheduling={"knowledge_demand":1}), self.source, "trial", prewarm=True)

    def test_only_offline_reconstruction(self):
        cmd, env = plan(self.stage, self.cp, self.source, "trial", prewarm=True)
        self.assertEqual(cmd[cmd.index("--network")+1], "none")
        self.assertNotIn("https_proxy", env)
        self.assertNotIn("dst=/runtime", str(cmd))
        self.assertNotIn("auth.json", str(cmd))
        self.assertIn("dst=/task/agent_harness_campaign.py,readonly", str(cmd))

    def test_binding_and_mount_checks(self):
        for source in (dict(self.source, Id="other"), dict(self.source, Name="/trial"),
                       dict(self.source, Mounts=self.source["Mounts"][1:])):
            with self.assertRaises(ValueError):
                plan(self.stage, self.cp, source, "trial")
        self.source["Mounts"][-1]["Source"] = str(self.stage/"work")
        with self.assertRaisesRegex(ValueError, "overlaps"):
            plan(self.stage, self.cp, self.source, "trial")

    @patch("regen.v5.preflight.preflight")
    @patch("internal.pm_fork.launch.subprocess.check_output")
    def test_failed_preflight_never_runs(self, docker, check):
        docker.return_value = json.dumps([self.source])
        check.side_effect = ValueError("mismatched ledger")
        with self.assertRaisesRegex(ValueError, "ledger"):
            launch(self.stage, live=True, auth_file=self.auth)
        check.assert_called_once_with(self.stage)
        self.assertEqual(docker.call_count, 1)


if __name__ == "__main__":
    unittest.main()
