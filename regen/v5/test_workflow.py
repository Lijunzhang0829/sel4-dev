import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from regen.v5.__main__ import prepare

HERE = Path(__file__).parent


def candidate(*deps, proof="by simp"):
    return dict(proof=proof, aux="", imports=list(deps))


class Workflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.source = self.base / "source.json"
        data = dict(contracts=[dict(id=f"c{i:04}", name=f"demo_{i}", context=[],
                                    statement=f'lemma demo_{i}: "True"', secret="not included")
                               for i in range(1, 6)])
        self.source.write_text(json.dumps(data))
        self.stage = self.base / "stage"
        prepare(self.source, self.stage)
        self.work = self.stage / "work"
        self.home = self.work / "state/synthetic"
        (self.work / "synthetic").mkdir()
        (self.work / "synthetic/contracts.json").write_bytes((self.stage / "task/benchmark.json").read_bytes())
        # Fake only the external native process. All CLI and file transactions are real.
        tool = self.base / "isabelle"
        tool.write_text('#!/bin/sh\necho HARNESS_COMPLETE\n')
        tool.chmod(0o755)

    def pm(self, *args, fail=False):
        r = subprocess.run([str(self.work/"pm"), "--synthetic", *args], cwd=self.work, text=True,
                           capture_output=True, env=dict(os.environ, PATH=str(self.base)+":"+os.environ["PATH"]))
        self.assertEqual(r.returncode != 0, fail, r.stdout+r.stderr)
        return r.stdout.strip()

    def batch(self, data):
        f = self.work / "input.json"
        f.write_text(json.dumps(data))
        return self.pm("check-batch", f).split()[0]

    def commit(self, data):
        self.pm("accept", self.batch(data))

    def test_plan_share_transfer(self):
        self.pm("plan", "a", "b", "c")
        tasks = json.loads(self.pm("tasks"))
        self.assertEqual(len(tasks), 5)
        p, q = tasks[-1], tasks[0]
        self.pm("need", q["owner"], q["id"], p["id"], "object access")
        self.assertEqual(json.loads(self.pm("tasks"))[0]["id"], p["id"])
        src = self.work / "helper"
        src.write_text('lemma shared_access: "True" by simp')
        self.pm("share", p["owner"], p["id"], src)
        hit = json.loads(self.pm("find", "shared_access"))[0]
        self.assertEqual(hit["state"], "draft")
        self.assertEqual(self.pm("draft", p["id"], hit["version"]), src.read_text())
        self.assertFalse((self.home / "selected.json").exists())
        src.write_text('lemma changed: "True" by simp')
        self.pm("share", p["owner"], p["id"], src)
        self.pm("draft", p["id"], hit["version"], fail=True)
        other = "b" if p["owner"] != "b" else "a"
        self.pm("assign", other, p["id"], "--from", p["owner"])
        self.pm("assign", other, p["id"], "--from", p["owner"], fail=True)
        self.assertEqual(len(json.loads(self.pm("events", "--since", "3"))), 2)
        self.commit({p["id"]: candidate()})
        self.assertEqual(json.loads(self.pm("tasks"))[0]["ready"], [p["id"]])

    def test_invalidation_and_stale_receipt(self):
        self.commit(dict(c0001=candidate(), c0002=candidate("c0001"), c0003=candidate("c0001"),
                         c0004=candidate("c0002", "c0003")))
        stale = self.batch(dict(c0005=candidate("c0004")))
        self.pm("build")
        run = self.batch(dict(c0001=candidate(proof="by auto")))
        self.pm("accept", run, fail=True)
        self.pm("accept", run, "--replace")
        self.pm("accept", stale, fail=True)
        self.assertEqual(set(json.loads((self.home/"selected.json").read_bytes())), {"c0001"})
        self.assertFalse((self.home / "built").is_symlink())
        self.assertEqual(len(json.loads((self.home/"invalidated"/(run+".json")).read_bytes())), 3)

    def test_concurrent_jobs_and_recovery(self):
        jobs = []
        for i in range(1, 4):
            f = self.work / f"{i}.json"
            f.write_text(json.dumps({f"c{i:04}":candidate()}))
            jobs.append(self.pm("submit", f))
        file = self.home / "jobs" / (jobs[0]+".json")
        file.write_text(json.dumps(dict(json.loads(file.read_bytes()), state="running", attempts=1)))
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            calls = [pool.submit(self.pm, "worker", "--once", "--floor-gib", "0") for _ in jobs]
            self.assertEqual(set(f.result() for f in calls), set(jobs))
        results = json.loads(self.pm("poll", *jobs, "--wait", "1"))
        self.assertEqual(results[0]["attempts"], 2)
        self.assertTrue(all(j["state"]=="accepted" for j in results))
        self.assertEqual(len(json.loads((self.home / "selected.json").read_bytes())), 3)

    def test_cross_owner_report_and_visibility(self):
        self.pm("plan", "a", "b", "c")
        tasks = json.loads(self.pm("tasks"))
        provider = tasks[0]
        consumer = next(x for x in tasks if x["owner"] != provider["owner"])
        item = candidate()
        item["aux"] = 'lemma shared_helper: "True" by simp'
        self.commit({provider["id"]: item, consumer["id"]: candidate(provider["id"])})
        hit = json.loads(self.pm("find", "shared_helper"))[0]
        self.assertEqual((hit["state"], hit["id"]), ("selected", provider["id"]))
        report = json.loads(self.pm("report"))
        self.assertEqual(report["cross_owner_imports"], 1)
        self.assertEqual(report["named_lemma_declarations"], 1)
        self.assertEqual(report["timings"]["check-batch"]["results"], {"passed": 1})

    def test_rejections(self):
        f = self.work / "batch"
        for data in [dict(c0001=candidate("c0001")), dict(c0001=candidate("c0002")),
                     dict(c0001=candidate(proof="sorry")), dict(c0006=candidate())]:
            f.write_text(json.dumps(data))
            self.pm("check-batch", f, fail=True)
        run = self.batch(dict(c0001=candidate()))
        (self.home/"runs"/run/"repo/Goal_c0001.thy").write_text("changed")
        self.pm("accept",run,fail=True)
        self.assertFalse((self.home/"selected.json").exists())

    def test_snapshot(self):
        self.commit(dict(c0001=candidate()))
        self.pm("build")
        with patch.dict(os.environ, CAMPAIGN_ID="test", CAMPAIGN_SECONDS="300"), \
             patch.object(sys, "path", [str(self.stage/"tooling"), *sys.path]):
            from regen.v5.task import agent_harness_campaign as app
        with patch.multiple(app, STATE=self.home, TASK=self.stage/"task", LOG=self.stage/"log"):
            self.assertTrue(app.verified_snapshot({"c0001"}))
            (self.home/"built/Goal_c0001.thy").write_text("bad bytes")
            self.assertFalse(app.verified_snapshot({"c0001"}))
            (self.home/"built/Goal_c0001.thy").unlink()
            self.assertFalse(app.freeze_snapshot({"c0001"}))

    def test_inventory_isolation(self):
        self.assertNotIn("secret", (self.stage/"task/benchmark.json").read_text())
        with self.assertRaises(FileExistsError):
            prepare(self.source, self.stage)
        self.pm("list")
        spec = self.work/"synthetic/contracts.json"
        spec.write_text(spec.read_text().replace("demo_1", "other"))
        self.pm("status", fail=True)
