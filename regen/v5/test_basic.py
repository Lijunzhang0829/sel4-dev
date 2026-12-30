"""Exercise the verification distribution without the development checkout on sys.path."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from .base import prepare
from .tooling.vero.isabelle.campaign_log import audit_timeline


class VerificationOnly(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        source = root / "input.json"
        source.write_text(json.dumps({"contracts": [dict(id="c0001", name="demo", context=[],
                                                       statement='lemma demo: "True"', proof="secret")]}))
        self.stage = root / "stage"
        prepare(source, self.stage)
        self.work = self.stage / "work"
        (self.work / "synthetic").mkdir()
        shutil.copyfile(self.stage / "task/benchmark.json", self.work / "synthetic/contracts.json")

    def command(self, *args, ok=True):
        r = subprocess.run(args, cwd=self.work, text=True, capture_output=True,
                           env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(r.returncode == 0, ok, (args, r.stdout, r.stderr))
        self.assertNotIn("Traceback", r.stderr)
        return r.stdout + r.stderr

    def test_distribution(self):
        self.assertTrue((self.stage / "task/verification-only").is_file())
        expected = {"pm", "manager.py", "probe_manager.py", "native.py", "probe", "probe-server",
                    "routing.py", "schedule.py", "health.py", "heaps.py", "pmtrace.py",
                    "resident.ML", "batch.ML", "probe.ML", "state", "synthetic"}
        self.assertEqual({p.name for p in self.work.iterdir()}, expected)
        self.assertNotIn("secret", (self.stage / "task/benchmark.json").read_text())
        self.command("bash", "-n", "../task/launch.sh")
        self.assertIn("demo", self.command("./pm", "--synthetic", "list"))
        self.assertIn("lemma demo", self.command("./pm", "--synthetic", "show", "c0001"))
        self.command("./pm", "--synthetic", "status")
        self.command("./pm", "--synthetic", "generate", "--full")
        for op in ("probe", "check", "check-batch", "serve"):
            self.assertNotIn("--library", self.command("./pm", op, "--help"))

    def test_reject_extensions(self):
        for op in ("plan", "tasks", "handoff", "assist", "library", "find", "exchange", "get-library"):
            self.command("./pm", op, "--help", ok=False)
        self.command("./pm", "probe", "--library", "x", ok=False)
        self.command("python3", "native.py", "check", "c0001", "--library", "x", ok=False)
        data = {"c0001": dict(proof="by simp", imports=[], aux="", libraries=[])}
        (self.work / "batch.json").write_text(json.dumps(data))
        result = self.command("./pm", "--synthetic", "check-batch", "batch.json", ok=False)
        self.assertIn("bad proposal", result)

    def test_inventory_audit(self):
        self.assertFalse(audit_timeline([], {}, "run", require_plan=False)["issues"])
        self.assertIn("initial_plan", audit_timeline([], {}, "run")["issues"])
        self.assertIn("selection_mismatch", audit_timeline([], {"c0001": {}}, "run",
                                                           require_plan=False)["issues"])
