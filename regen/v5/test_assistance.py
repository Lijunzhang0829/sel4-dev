"""Offline tests of subgoal coordination through the staged pm CLI."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import subprocess
import time
import unittest
from unittest.mock import patch

from . import test_workflow as fixture
from .work.pmtrace import fingerprint


class Assistance(unittest.TestCase):
    pm = fixture.Workflow.pm
    batch = fixture.Workflow.batch
    commit = fixture.Workflow.commit

    def setUp(self):
        fixture.Workflow.setUp(self)
        self.enterContext(patch.dict(os.environ, PM_AGENT="main", PM_MAX_AGENTS="3"))
        self.pm("plan", "main")
        self.draft = self.work / "conditional.thy"
        self.statement = 'lemma private_subgoal: "P ⟹ P"'
        self.draft.write_text(self.statement + " by simp\n")

    def assist(self, *args, actor="main", fail=False):
        with patch.dict(os.environ, PM_AGENT=actor):
            raw = self.pm("assist", *args, fail=fail)
        if not fail:
            return json.loads(raw)

    def create(self, *args):
        self.pm("join", "peer")
        return self.assist("create", "c0001", "peer", self.statement, *args)["id"]

    def test_roles_recovery_and_no_proof_credit(self):
        before = self.pm("tasks")
        key = self.create()
        self.assertEqual(self.pm("tasks"), before)
        self.assertEqual(json.loads(self.pm("tasks", "peer")), [])
        self.assist("integrate", key, "premature", fail=True)
        self.assist("complete", key, self.draft, fail=True)
        self.assist("cancel", key, "not my goal", actor="peer", fail=True)
        self.assist("progress", key, "private_progress", actor="peer")
        for cmd in ("brief", "handoff"):
            packet = json.loads(self.pm(cmd, "peer"))
            self.assertEqual(packet["assist_count"], 1)
            self.assertEqual(packet["assists"][0]["status"], "in_progress")
        scoped = json.loads(self.pm("handoff", "peer", "--target", "c0001"))
        self.assertFalse(scoped["focus"])
        self.assertEqual(scoped["assists"][0]["progress_preview"], "private_progress")
        advice = json.loads(self.pm("advise"))
        self.assertNotIn("peer", advice["idle"])
        self.assertEqual(advice["worker_activity"]["peer"], ["assisting"])
        self.assertIn("owning", advice["worker_activity"]["main"])
        self.assertEqual(self.assist("show", key)["progress"], "private_progress")
        result = self.assist("complete", key, self.draft, actor="peer")
        self.assertEqual(result["artifact"]["sha256"], hashlib.sha256(self.draft.read_bytes()).hexdigest())
        self.assertFalse(result["publishable"])
        self.assertIn("review_assistance", json.loads(self.pm("advise"))["options"])
        self.assertEqual(json.loads(self.pm("handoff", "main"))["assists"][0]["status"], "completed")
        self.assist("progress", key, "too late", actor="peer", fail=True)
        self.assist("integrate", key, "wrong owner", actor="peer", fail=True)
        self.assist("integrate", key, "copied into private_aux")
        self.assertIn("available", json.loads(self.pm("advise"))["worker_activity"]["peer"])
        self.assertEqual(self.assist("list"), [])
        self.assertEqual(self.assist("list", "--all")[0]["status"], "integrated")
        self.assist("cancel", key, "closed", fail=True)
        self.assertEqual(self.pm("tasks"), before)
        self.assertFalse((self.home / "selected.json").exists())
        self.assertFalse((self.home / "built").is_symlink())
        self.assertEqual(list((self.home / "runs").iterdir()), [])
        log = (self.work / "state/timeline.jsonl").read_text()
        self.assertIn("board_assist_complete", log)
        self.assertNotIn("private_", log)

    def test_joint_target_is_not_a_routine_transfer(self):
        key = self.create()
        self.assertNotIn("joint_targets", json.loads(self.pm("advise")))
        self.pm("join", "next")
        for working in (1, 0):
            advice = json.loads(self.pm("advise"))
            self.assertNotIn("c0001", advice["transferable"])
            self.assertEqual(advice["joint_targets"], [dict(target="c0001",
                             owner="main", working=working, awaiting_review=1-working)])
            if working:
                self.assist("complete", key, self.draft, actor="peer")
        self.assist("integrate", key, "reviewed")
        advice = json.loads(self.pm("advise"))
        self.assertIn("c0001", advice["transferable"])
        self.assertNotIn("joint_targets", advice)

    def test_factor_only_proposes_an_intact_versioned_delivery(self):
        key = self.create()
        path = self.work / "input.json"
        original = self.draft.read_text().strip()
        prefix = 'lemma prior: "True" by simp\n'
        item = fixture.candidate()
        def write(aux):
            item["aux"] = aux
            path.write_text(json.dumps({"c0001": item}))
        write(prefix + original)
        self.assist("factor", key, path, fail=True)
        self.assist("complete", key, self.draft, actor="peer")
        self.assist("factor", key, path, actor="peer", fail=True)
        proposal = self.assist("factor", key, path)["c0001"]
        self.assertEqual(proposal["aux"], prefix)
        self.assertEqual(proposal["libraries"][0]["aux"], original)
        self.assertEqual(proposal["proof"], item["proof"])
        self.assist("integrate", key, "included")
        split = self.assist("factor", key, path, "--prefix")["c0001"]
        self.assertEqual(split["aux"], "")
        self.assertEqual(split["libraries"][0]["aux"], prefix + original)
        for invalid in (prefix, original+"\n"+original, "(* "+original+" *)"):
            write(invalid)
            self.assist("factor", key, path, fail=True)
        write(original)
        self.draft.write_text(original+"\nchanged")
        self.assist("factor", key, path, fail=True)
        self.assertFalse((self.home / "selected.json").exists())
        self.assertEqual(list((self.home / "runs").iterdir()), [])

    def test_role_transfer_and_retirement(self):
        key = self.create()
        self.pm("join", "next")
        self.assist("progress", key, "try induction", actor="peer")
        self.assist("handoff", key, "next", "resume", actor="peer", fail=True)
        self.assist("handoff", key, "next", "resume")
        self.assist("complete", key, self.draft, actor="peer", fail=True)
        self.assertEqual(self.assist("show", key)["progress"], "try induction")
        self.pm("assign", "peer", "c0001", "--from", "main")
        self.pm("retire", "next", "--to", "main")
        task = self.assist("show", key)
        self.assertEqual((task["owner"], task["helper"]), ("peer", "main"))
        self.assertEqual((task["previous_helper"], task["handoff"]), ("next", "resume"))
        self.pm("join", "next")
        self.assist("progress", key, "old helper", actor="next", fail=True)
        self.assist("complete", key, self.draft)
        self.assist("integrate", key, "old owner", fail=True)
        self.pm("retire", "peer", "--to", "main")
        self.assist("integrate", key, "recovered")
        self.assertEqual(self.assist("show", key)["owner"], "main")

    def test_versions_and_stale_draft(self):
        self.commit(dict(c0002=fixture.candidate(), c0003=fixture.candidate("c0002")))
        ctx = self.work / "context.thy"
        ctx.write_text("fix x")
        key = self.create("--context", ctx, "--dep", "c0003")
        task = self.assist("show", key)
        self.assertEqual(set(task["versions"]), {"c0002", "c0003"})
        self.assist("create", "c0001", "peer", "same", "--dep", "c0004", fail=True)
        self.commit(dict(c0005=fixture.candidate()))
        self.assertEqual(self.assist("show", key)["status"], "assigned")
        self.assist("complete", key, self.draft, actor="peer")
        replacement = self.batch(dict(c0002=fixture.candidate(proof="by auto"),
                                      c0003=fixture.candidate("c0002")))
        self.pm("accept", replacement, "--replace")
        self.assist("integrate", key, "outdated", fail=True)
        self.assertEqual(self.assist("show", key)["reason"], "dependency_changed")
        task2 = self.assist("create", "c0001", "peer", self.statement, "--context", ctx, "--dep", "c0003")
        self.assertNotEqual(task["context_version"], task2["context_version"])
        ctx.write_text("fix y")
        self.assertEqual(self.assist("show", task2["id"])["reason"], "context_changed")
        ctx.write_text("fix x")
        self.assertEqual(self.assist("show", task2["id"])["status"], "stale")
        key = self.assist("create", "c0001", "peer", self.statement)["id"]
        self.assist("complete", key, self.draft, actor="peer")
        self.draft.write_text("changed")
        self.assist("integrate", key, "wrong file", fail=True)
        self.assertEqual(self.assist("show", key)["reason"], "artifact_changed")

    def test_parent_selection_cancellation_and_single_agent(self):
        self.assist("create", "c0001", "absent", self.statement, fail=True)
        self.assist("create", "c0001", "main", " ", fail=True)
        key = self.assist("create", "c0001", "main", self.statement)["id"]
        self.assist("cancel", key, "new strategy")
        self.assist("progress", key, "closed", fail=True)
        key = self.create()
        self.commit(dict(c0001=fixture.candidate()))
        self.assertIn("peer", json.loads(self.pm("advise"))["idle"])
        self.assertEqual(self.assist("show", key)["reason"], "target_selected")
        self.assist("create", "c0001", "peer", self.statement, fail=True)
        self.assertEqual(self.assist("list"), [])

    def test_competing_assignments(self):
        self.pm("join", "peer")
        self.pm("join", "other")

        def delegate(helper):
            return subprocess.run([str(self.work / "pm"), "--synthetic", "assist", "create",
                                   "c0001", helper, self.statement], cwd=self.work, capture_output=True)
        with ThreadPoolExecutor(2) as pool:
            attempts = list(pool.map(delegate, ["peer", "other"]))
        self.assertEqual(sorted(a.returncode for a in attempts), [0, 1])
        self.assertIn(b"already open", next(a.stderr for a in attempts if a.returncode))
        self.assertEqual(len(self.assist("list")), 1)
        self.assist("create", "c0001", "other", "different statement", actor="peer", fail=True)
        for i in range(5):
            self.assist("create", "c0001", "peer", f"x = {i}")
        packet = json.loads(self.pm("brief", "main"))
        self.assertEqual(packet["assist_count"], 6)
        self.assertEqual(len(packet["assists"]), 4)

    def test_probe_identity_result_and_bytes(self):
        ctx = self.work / "context.thy"
        ctx.write_text("fix x\n")
        self.commit(dict(c0002=fixture.candidate()))
        key = self.create("--context", ctx, "--dep", "c0002")
        probe_id = "a" * 32
        lane = self.work / "state/probe"
        request = lane / probe_id / "input"
        request.parent.mkdir()
        body = self.draft.read_text()
        prefix = ['\nlemma demo_2: "True"\nby simp\n', ctx.read_text() + "\n"]

        def inputs(parts):
            request.write_text(probe_id + "S0" + chr(1).join([*parts, body]))
            return dict(request_hash=fingerprint(["0", parts, body]), context_hash=fingerprint(["0", parts]))

        row = dict(probe_id=probe_id, agent_id="peer", logical_target="c0001", queued=time.time(),
                   probe_purpose="helper", publishable=False, status="partial",
                   **inputs(prefix))
        args = ("complete", key, self.draft, "--probe", probe_id)
        for change in [dict(agent_id="main"), dict(logical_target="c0002"), dict(status="running"),
                       dict(probe_purpose="proof"), dict(request_hash="wrong"), dict(queued=0),
                       dict(context_hash="wrong"),
                       dict(status="verified"), dict(publishable=True)]:
            (lane / "probes.jsonl").write_text(json.dumps({**row, **change}) + "\n")
            self.assist(*args, actor="peer", fail=True)
        for missing in (prefix[:1], prefix[1:]):
            (lane / "probes.jsonl").write_text(json.dumps({**row, **inputs(missing)}) + "\n")
            self.assist(*args, actor="peer", fail=True)
        inputs(prefix)
        (lane / "probes.jsonl").write_text(json.dumps(row) + "\n")
        self.draft.write_text("different bytes")
        self.assist(*args, actor="peer", fail=True)
        self.draft.write_text(body)
        task = self.assist(*args, actor="peer")
        self.assertEqual(task["probe"]["status"], "partial")
        self.assertEqual(task["probe"]["probe_id"], probe_id)
        self.assertFalse(task["probe"]["publishable"])
        self.assertEqual(set(json.loads((self.home / "selected.json").read_text())), {"c0002"})
