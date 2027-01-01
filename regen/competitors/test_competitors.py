import concurrent.futures
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from regen.competitors import coord, stage


class CoordinationTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(coord.os.environ, CODEX_THREAD_ID=""))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        (self.work / "files").mkdir()
        self.runid = "a" * 32
        self.cfg = dict(benchmark="example", method="hunt", wallet=1000,
                        roles=dict.fromkeys(["h1", "h2", "h3"], "hunter"),
                        prices={f"c{i:04}": 100 for i in range(1, 15)})
        self.receipt = self.work / "state/refine/runs" / self.runid
        self.receipt.mkdir(parents=True)
        self.make_receipt()

    def make_receipt(self, status="passed", aux=""):
        row = dict(benchmark_id="example", operation="check", status=status, target="c0001", run=self.runid)
        (self.receipt / "result.json").write_text(json.dumps(row))
        (self.receipt / "submission.json").write_text(json.dumps(dict(aux=aux)))

    def call(self, actor, op, *args):
        return coord.transact(self.work, self.cfg, actor, op, args)

    def test_role_binding(self):
        with patch.dict(coord.os.environ, CODEX_THREAD_ID="first"):
            self.call("h1", "lock", "c0001")
            with self.assertRaises(ValueError):
                self.call("h2", "lock", "c0002")
        with patch.dict(coord.os.environ, CODEX_THREAD_ID="second"):
            with self.assertRaises(ValueError):
                self.call("h1", "lock", "c0002")

    def test_parallel_lock(self):
        def lock(actor):
            try:
                self.call(actor, "lock", "c0001")
                return 1
            except ValueError:
                return 0
        with concurrent.futures.ThreadPoolExecutor() as executor:
            self.assertEqual(sum(executor.map(lock, self.cfg["roles"])), 1)
        s = self.call("h1", "status")
        self.assertEqual(sum(s["balance"].values()), 2990)
        self.assertEqual(s["fees"], 10)

    def test_expiry_and_cap(self):
        with patch.object(coord.time, "time", return_value=1):
            for i in range(1, 11):
                self.call("h1", "lock", f"c{i:04}")
            with self.assertRaises(ValueError):
                self.call("h1", "lock", "c0011")
        with patch.object(coord.time, "time", return_value=86401):
            self.call("h2", "lock", "c0001")
            self.assertEqual(len(self.call("h2", "status")["locks"]), 1)

    @patch.object(subprocess, "run")
    def test_escrow(self, accept):
        self.call("h3", "lock", "c0001")
        with self.assertRaises(ValueError):
            self.call("h1", "post", "c0001", "1001", 'lemma a: "True"')
        k = self.call("h1", "post", "c0001", "25", 'lemma a: "True"')
        text = self.call("h2", "offer", k, "by simp")
        self.make_receipt(aux=text)
        self.call("h1", "commit", self.runid)
        with self.assertRaises(ValueError):
            self.call("h2", "commit", self.runid)
        accept.assert_called_once()
        s = self.call("h1", "status")
        self.assertEqual(s["balance"], dict(h1=975, h2=1025, h3=1090))
        self.assertEqual(s["paid"][k]["solver"], "h2")

    @patch.object(subprocess, "run")
    def test_failed_check_and_failed_accept(self, accept):
        self.make_receipt("failed")
        with self.assertRaises(ValueError):
            self.call("h1", "commit", self.runid)
        accept.assert_not_called()
        self.make_receipt()
        accept.side_effect = subprocess.CalledProcessError(1, "pm")
        with self.assertRaises(subprocess.CalledProcessError):
            self.call("h1", "commit", self.runid)
        self.assertFalse(self.call("h1", "status")["paid"])

    @patch.object(subprocess, "run")
    def test_partial(self, accept):
        row = dict(benchmark_id="example", operation="check-batch", status="partial",
                   verified=["c0001"], run=self.runid)
        (self.receipt / "result.json").write_text(json.dumps(row))
        (self.receipt / "submission.json").write_text('{"c0001":{"aux":""},"c0002":{}}')
        self.call("h2", "commit", self.runid)
        self.assertEqual(set(self.call("h2", "status")["paid"]), {"c0001"})
        self.assertEqual(accept.call_args.args[0][-1], "--partial")

    @patch.object(subprocess, "run")
    def test_alpha(self, accept):
        self.cfg.update(method="alpha", targets=["c0001"],
                        roles=dict(root="orchestrator", a="architect", i="integrator",
                                   l="lead", w="worker", v="worker"))
        self.call("root", "team", "l", "w")
        self.call("root", "team", "l", "v")
        self.call("a", "plan", "plan")
        self.call("l", "assign", "w", "c0001")
        for bad in [("l", "assign", "v", "c0001"), ("v", "submit", self.runid),
                    ("i", "commit", self.runid), ("root", "commit", self.runid)]:
            with self.assertRaises(ValueError):
                self.call(*bad)
        self.call("w", "submit", self.runid)
        self.call("i", "return", "c0001", "revise")
        self.call("l", "release", "w", "c0001")
        self.call("l", "assign", "v", "c0001")
        self.call("v", "submit", self.runid)
        self.call("i", "commit", self.runid)
        accept.assert_called_once()
        self.assertEqual(self.call("a", "status")["completed"], {"c0001": self.runid})

    def test_wrong_benchmark_and_unrelated_offer(self):
        self.cfg["benchmark"] = "other"
        with self.assertRaises(ValueError):
            self.call("h1", "commit", self.runid)
        self.cfg["benchmark"] = "example"
        k = self.call("h1", "post", "c0001", "25", 'lemma a: "True"')
        self.call("h2", "offer", k, "by simp")
        self.make_receipt(aux='lemma b: "True" by simp')
        with patch.object(subprocess, "run"):
            self.call("h3", "commit", self.runid)
        self.assertNotIn(k, self.call("h1", "status")["paid"])

    def test_prices_and_sanitization(self):
        source = self.work / "input.json"
        data = json.loads((stage.HERE / "tiny.json").read_bytes())
        data["contracts"][0]["proof"] = "PRIVATE_TEST_PROOF"
        source.write_text(json.dumps(data))
        prices = self.work / "prices.json"
        out = self.work / "run"
        prices.write_text('{"c0001":1}')
        with self.assertRaises(ValueError):
            stage.prepare("hunt", source, out, prices=prices)
        self.assertFalse(out.exists())
        prices.write_text('{"c0001":80,"c0002":130}')
        stage.prepare("hunt", source, out, prices=prices)
        self.assertNotIn("PRIVATE_TEST_PROOF", (out / "task/benchmark.json").read_text())
        cfg = json.loads((out / "task/method.json").read_bytes())
        self.assertEqual(cfg["prices"], {"c0001": 80, "c0002": 130})
        self.assertEqual(len(cfg["roles"]), 8)

    def test_release(self):
        stages = []
        for method in ("hunt", "alpha"):
            out = self.work / method
            stage.prepare(method, stage.HERE / "tiny.json", out)
            stages.append(json.loads((out / "manifest.json").read_bytes()))
        changed = {k for k in stages[0] if stages[0][k] != stages[1][k]}
        self.assertEqual(changed, {"task/method.json", "task/METHOD.md", "task/CONTINUE.txt", "task/PROMPT.md"})
        with self.assertRaises(ValueError):
            stage.prepare("hunt", stage.HERE / "tiny.json", self.work / "bad", archive=stage.HERE / "tiny.json")
