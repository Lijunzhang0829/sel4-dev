"""Queue, receipt and selection tests. Only the external checker is simulated."""
import json
import os
import shutil
import subprocess
import unittest

from . import test_workflow as fixture
from .test_workflow import candidate


class Partial(unittest.TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm
    commit = fixture.Workflow.commit
    batch = fixture.Workflow.batch

    def simulate(self, names, *, loaded=None, code=0):
        # File protocol matches batch.ML. No receipt is inferred from diagnostics.
        tool = self.base / "isabelle"
        script = ['#!/bin/sh', 'echo "*** proof failed"']
        for k in names if loaded is None else loaded:
            script.append(f"""echo 'Loading theory "Refine_Proofs.Goal_{k}"'""")
        if names:
            script.append('printf "%s\\n" ' + ' '.join("Goal_"+k for k in names) +
                          ' > "../verified-$PM_NATIVE_RUN"')
        script.append(f'exit {code}')
        tool.write_text('\n'.join(script)+'\n')

    def submit(self, batch, partial=True):
        path = self.base / "input"
        path.write_text(json.dumps(batch))
        j = self.pm("submit", path, *(["--partial"] if partial else []))
        self.pm("worker", "--once", "--floor-gib", "0")
        return json.loads(self.pm("poll", j))[0]

    def test_probe_timeout_phase_and_reuse_report(self):
        log = self.work/"state/probe/probes.jsonl"
        with log.open("w") as stream:
            for i in range(3):
                print(json.dumps(dict(run=str(i), time=2, queued=1, status="error", seconds=1,
                    probe_purpose="helper", prefix_segments=3, resumed_segments=i, stored_segments=1,
                    ml_timeout=i < 2, body_started=i == 1)), file=stream)
        summary = json.loads(self.pm("report"))["timings"]["probe"]
        self.assertEqual(summary["timeouts"], {"prefix":1, "body":1})
        self.assertEqual(summary["resumed_segments"], 3)
        self.assertEqual(summary["prefix_segments"], 9)
        self.assertEqual(summary["purposes"], {"helper":3})

    def test_partial_selection(self):
        self.simulate(["c0001","c0002"])
        items = dict(c0001=candidate(), c0002=candidate("c0001"), c0003=candidate())
        row = self.submit(items)
        self.assertEqual(row["state"], "partial")
        self.assertEqual(row["verified"], ["c0001","c0002"])
        self.assertEqual(row["unverified"], ["c0003"])
        self.assertEqual(set(json.loads((self.home/"selected.json").read_text())), set(row["verified"]))
        self.assertIn("2 checked, 2 selected", self.pm("status"))
        metrics = json.loads(self.pm("report"))["timings"]["check-batch"]
        self.assertEqual((metrics["verified"], metrics["unverified"]), (2, 1))
        self.pm("accept", row["run"], fail=True)
        self.pm("accept", row["run"], "--partial", "--replace", fail=True)
        self.pm("accept", row["run"], "--partial")
        run = self.home/"runs"/row["run"]
        (run/("verified-"+row["run"])).write_text("Goal_c0003")
        self.pm("accept", row["run"], "--partial", fail=True)

    def test_no_partial_without_fresh_closed_subset(self):
        items = dict(c0001=candidate(), c0002=candidate("c0001"), c0003=candidate("c0002"))
        for names, loaded, code in [([], [], 0), (["c0003"], None, 0),
                (["c0001","c0003"], None, 0), (["c0001"], [], 0),
                (["c0001"], None, 137), (["c0001"], None, 1),
                (["c0001","c0001"], None, 0), (list(items), None, 0)]:
            with self.subTest(names=names, code=code, loaded=loaded):
                self.simulate(names, loaded=loaded, code=code)
                run = self.pm("check-batch", self.write(items), "--partial", fail=True).split()[0]
                self.pm("accept", run, "--partial", fail=True)
                self.assertFalse((self.home/"selected.json").exists())

    def write(self, items):
        path=self.base/"batch"
        path.write_text(json.dumps(items))
        return path

    def test_partial_rejects_mutated_source_or_submission(self):
        items = dict(c0001=candidate(), c0002=candidate())
        self.simulate(["c0001"])
        for name in ("repo/Goal_c0001.thy", "submission.json", "manifest.json"):
            run = self.pm("check-batch", self.write(items), "--partial", fail=True).split()[0]
            (self.home/"runs"/run/name).write_text("{}")
            self.pm("accept", run, "--partial", fail=True)
            self.assertFalse((self.home/"selected.json").exists())

    def test_partial_with_shared_library(self):
        lib = dict(aux='lemma named_demo: "True" by simp', arch=False, imports=["c0001"])
        self.simulate(["c0001", "c0002"])
        row = self.submit(dict(c0001=candidate(),
            c0002=dict(candidate("c0001"), libraries=[lib]), c0003=candidate()))
        self.assertEqual(row["state"], "partial")
        self.assertIn("Library_", self.pm("find", "named_demo"))
        self.assertEqual(json.loads((self.home/"selected.json").read_text())["c0002"]["libraries"], [lib])

    def test_opt_in_full_success_uses_normal_receipt(self):
        row = self.submit(dict(c0001=candidate(), c0002=candidate("c0001")))
        self.assertEqual(row["state"], "accepted")
        self.pm("accept", row["run"])
        self.assertIn("2 checked, 2 selected", self.pm("status"))

    def test_default_atomic_and_conflict(self):
        self.commit(dict(c0001=candidate()))
        self.simulate(["c0001"])
        items=dict(c0001=candidate(proof="by auto"), c0002=candidate())
        self.assertEqual(self.submit(items, partial=False)["state"], "failed")
        self.assertEqual(self.submit(items)["state"], "conflict")
        self.assertEqual(json.loads((self.home/"selected.json").read_text()),dict(c0001=candidate()))

    def test_pending_receipt_rejects_transitive_drift(self):
        self.commit(dict(c0001=candidate(),c0002=candidate("c0001")))
        tool = self.base/"isabelle"
        original=tool.read_bytes()
        self.simulate(["c0003"])
        items=dict(c0003=candidate("c0002"),c0004=candidate())
        run=self.pm("check-batch", self.write(items), "--partial", fail=True).split()[0]
        tool.write_bytes(original)
        self.pm("accept", self.batch(dict(c0001=candidate(proof="by auto"),c0002=candidate("c0001"))), "--replace")
        self.pm("accept",run,"--partial",fail=True)
        self.assertNotIn("c0003",json.loads((self.home/"selected.json").read_text()))

    def test_restore_checks_partial_evidence(self):
        from .restore import verify
        native=self.work/"native.py"
        native.write_text(native.read_text().replace("/task/benchmark.json",str(self.stage/"task/benchmark.json")))
        def cli(*args):
            return subprocess.run([str(self.work/"pm"), *args], cwd=self.work, text=True,
                capture_output=True, env=dict(os.environ, PATH=str(self.base)+":"+os.environ["PATH"],
                                             CAMPAIGN_ID="fixture",PM_AGENT="main"))
        self.simulate(["c0001"])
        self.assertEqual(cli("plan","a").returncode,0)
        res=cli("check-batch",self.write(dict(c0001=candidate(),c0002=candidate())),"--partial")
        self.assertEqual(res.returncode,3)
        run=res.stdout.split()[0]
        self.assertEqual(cli("accept",run,"--partial").returncode,0)
        log=self.base/"log"
        (log/"cutoff").mkdir(parents=True)
        (log/"result.json").write_text('{"native_slots":4}')
        state=self.work/"state"
        shutil.copy(state/"refine/selected.json",log/"cutoff")
        shutil.copy(state/"timeline.jsonl",log)
        self.assertEqual(verify(self.stage,self.base,"fixture"),1)
        (state/"refine/runs"/run/("verified-"+run)).unlink()
        with self.assertRaises(ValueError):
            verify(self.stage,self.base,"fixture")
