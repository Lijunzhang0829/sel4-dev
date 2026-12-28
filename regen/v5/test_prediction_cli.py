"""Staged integration and real Isabelle cases for explicit feedback lookup."""
import json
import io
import os
from pathlib import Path
import subprocess
import runpy
import sys
import unittest
from unittest.mock import patch

if __package__:
    from . import test_workflow as fixture
    from .test_capacity import held
    from .work import knowledge_events, native, prepare_facts
    from .knowledge import analyze


class PredictionCLI(unittest.TestCase):
    def setUp(self):
        fixture.Workflow.setUp(self)
        env = patch.dict(os.environ, PM_AGENT="a", CODEX_THREAD_ID="thread1", PM_ATTEMPT="try1",
                         PM_KNOWLEDGE_DEMAND="on", PM_REPOSITORY_RANKING="on")
        env.start()
        self.addCleanup(env.stop)
        self.lane = self.work / "state/probe"
        self.lane.joinpath("generation").write_text("first")
        self.lane.joinpath("server.log").touch()

    def pm(self, *args, **kwargs):
        return fixture.Workflow.pm(self, *args, **kwargs)

    def batch(self, data):
        return fixture.Workflow.batch(self, data)

    def events(self):
        return [json.loads(line) for line in (self.work / "state/timeline.jsonl").read_text().splitlines()]

    def probe(self, *args):
        def reply(source, target):
            pid = source.parent.name
            with (self.lane / "server.log").open("a") as log:
                log.write(f'PROBE_START {pid}\nPROBE_BODY {pid} 0.00\n'
                          f'PROBE_COMMAND {pid} active body 0 2 2 1 - by\n'
                          'PROBE_ERROR Failed to finish proof\n'
                          'goal (1 subgoal):\n 1. demoSymbol secretData\n'
                          f'PROBE_DONE {pid}\n')
        out = io.TextIOWrapper(io.BytesIO(), write_through=True)
        argv = ["probe", "--raw", "--target", "c0004", "--purpose", "helper", *args]
        with patch.dict(sys.modules, native=native, knowledge_events=knowledge_events), \
                patch.object(native.tr, "ROOT", self.work), patch.object(native, "ROOT", self.work), \
                patch.object(sys, "argv", argv), held(self.lane / "server.lock"), \
                patch("os.link", reply), patch.object(sys, "stdout", out), patch.object(sys, "stderr", io.StringIO()), \
                patch.object(sys, "stdin", io.StringIO('lemma demo: "secretData"\nby simp')):
            main = runpy.run_path(str(self.work/"probe"))["main"]
            with patch.dict(main.__globals__, Inventory=lambda: native.Inventory(True)):
                self.assertEqual(main(), 1)
        self.assertNotIn(b"demoSymbol_def", out.buffer.getvalue())
        return out.buffer.getvalue().split()[0].decode()

    def test_on_demand_only_and_provenance(self):
        def export(path):
            path.write_text("fact\tArch.demoSymbol_def\tdemoSymbol_def\tPRIVATE proposition\nPM_EXPORT_DONE\n")
        prepare_facts.prepare(self.work/"state/foundation", "e"*64, export)
        fixture.Workflow.commit(self, {"c0001": dict(fixture.candidate(), aux='lemma aux_demoSymbol: "True" by simp')})
        pid = self.probe("--dep", "c0001")
        source, demand = self.events()[-2:]
        self.assertEqual(demand["probe_event_id"], source["event_id"])
        self.assertTrue(demand["has_command"])
        args = ["find", "--from-probe", pid]
        hits = json.loads(self.pm(*args))
        self.assertEqual([h["name"] for h in hits], ["Arch.demoSymbol_def", "aux_demoSymbol"])
        self.assertEqual(hits[0]["reason"], "goal_definition")
        ranked, result = self.events()[-2:]
        self.assertEqual(ranked["graph"]["probe_scope"], "compatible")
        self.assertEqual(ranked["scores"][0]["output_slot"], 2)
        self.assertEqual(ranked["effective_intent"], "discover")
        self.assertEqual(result["ranking_id"], ranked["event_id"])
        self.pm("decision", "c0004", "-", "local", "--hit", hits[0]["hit_id"], "--name", hits[0]["name"])
        report = analyze(self.events())
        self.assertEqual(report["prediction"]["demand_decisions_by_choice"], {"local":1})
        self.assertEqual(report["rows"][0]["prediction"]["reason"], "goal_definition")
        self.assertEqual(len(json.loads(self.pm(*args, "--limit", "1"))), 1)
        self.assertEqual(self.events()[-2]["scores"], [])
        self.assertEqual(sum(e["event_type"] == "probe_queued" for e in self.events()), 1)
        data = str(self.events()) + (self.home/"demands"/(pid+".json")).read_text()
        for raw in ("PRIVATE proposition", "secretData", "Failed to finish proof", "by simp"):
            self.assertNotIn(raw, data)

    def test_scope_and_tampering(self):
        pid = self.probe()
        args = ["find", "--from-probe", pid]
        for opts in (["--target", "c0003"], ["--limit", "0"], ["--fact", "x"], ["--context", "input"],
                     ["--full"], ["--dep", "c0001"], ["text"]):
            self.pm(*args, *opts, fail=True)
        for override in [dict(CODEX_THREAD_ID="thread2"), dict(CAMPAIGN_ID="different"), dict(PM_KNOWLEDGE_DEMAND="record")]:
            with patch.dict(os.environ, override):
                self.pm(*args, fail=True)
        for name in ("input", "diagnostic.log"):
            path = self.lane/pid/name
            original = path.read_bytes()
            path.write_bytes(original + b"changed")
            self.pm(*args, fail=True)
            path.write_bytes(original)
        self.assertFalse(any(e["event_type"] == "knowledge_ranked" for e in self.events()))

    def test_observation_modes(self):
        for policy in ("off", "record"):
            with patch.dict(os.environ, PM_KNOWLEDGE_DEMAND=policy):
                pid = self.probe()
            event = self.events()[-1]
            self.assertEqual(event["event_type"], "knowledge_demand" if policy == "record" else "probe_finished")
            self.assertFalse((self.home/"demands"/(pid+".json")).exists())
            self.pm("find", "--from-probe", pid, fail=True)
        self.assertEqual(analyze(self.events())["prediction"]["unavailable"], {"lookup": 2})

    def test_feedback_excludes_cycles_and_drops_replaced_scope(self):
        fixture.Workflow.commit(self, {
            "c0004": fixture.candidate(),
            "c0002": dict(fixture.candidate("c0004"), aux='lemma circular_demoSymbol: "True" by simp'),
            "c0001": dict(fixture.candidate(), aux='lemma old_demoSymbol: "True" by simp')})
        pid = self.probe("--dep", "c0001")
        replacement = self.batch({"c0001": dict(fixture.candidate(), aux='lemma new_demoSymbol: "True" by simp')})
        self.pm("accept", replacement, "--replace")
        hits = json.loads(self.pm("find", "--from-probe", pid))
        self.assertEqual([h["name"] for h in hits], ["new_demoSymbol"])
        report = self.events()[-2]
        self.assertEqual(report["graph"]["probe_scope"], "changed")
        self.assertEqual(report["base_status"], "index_unavailable")

    def test_optional_projection_failure_preserves_lexical_result(self):
        fixture.Workflow.commit(self, {"c0001": dict(fixture.candidate(), aux='lemma shared: "True" by simp')})
        args = ["find", "shared", "--target", "c0004"]
        original = self.pm(*args)
        ledger, = (self.home/"exposure").glob("*.json")
        ledger.write_text("incomplete")
        self.assertEqual(original, self.pm(*args))
        self.assertEqual(self.events()[-2]["status"], "fallback")
        self.assertEqual(original, self.pm(*args))
        self.assertEqual(self.events()[-2]["status"], "ranked")

    def test_discovery_shadow_exposure_and_audit(self):
        fixture.Workflow.commit(self, {
            "c0001": dict(fixture.candidate(), aux='lemma fetch_first: "True" by simp'),
            "c0002": dict(fixture.candidate(), aux='lemma fetch_second: "True" by simp'),
            "c0003": fixture.candidate("c0002", proof="by (rule fetch_second)")})
        args = ["find", "fetch", "--target", "c0004", "--limit", "1"]
        with patch.dict(os.environ, PM_REPOSITORY_RANKING="off"):
            baseline = self.pm(*args)
        with patch.dict(os.environ, PM_REPOSITORY_RANKING="shadow"):
            self.assertEqual(self.pm(*args), baseline)
        rank = self.events()[-2]
        self.assertTrue(rank["would_change"])
        self.assertFalse(rank["changed"])
        self.assertEqual(rank["scores"][0]["baseline"]["name"], "fetch_first")
        hit = json.loads(self.pm(*args, "--intent", "discover"))[0]
        self.assertEqual(hit["name"], "fetch_second")
        self.pm("decision", "c0004", "c0002", "import", "--name", hit["name"], "--hit", hit["hit_id"])
        report = analyze(self.events())
        self.assertEqual(report["prediction"]["promoted_into_window_decisions_by_choice"], {"import": 1})
        self.pm(*args, "--intent", "reuse")
        self.assertGreater(self.events()[-2]["scores"][0]["E"], 0)
        with patch.dict(os.environ, CODEX_THREAD_ID="thread2"):
            self.pm(*args)
            self.assertEqual(self.events()[-2]["scores"][0]["E"], 0)
        self.pm("find", "--fact", "fetch_first", "--target", "c0004")
        self.assertNotIn("ranking_id", self.events()[-1])
        self.pm("find", "fetch", "--intent", "reuse", fail=True)


def native_cases():
    timeline = Path("state/timeline.jsonl")
    def events():
        return [json.loads(line) for line in timeline.read_text().splitlines()]

    env = dict(os.environ, PM_ATTEMPT="native-demand", CODEX_THREAD_ID="demand-native")
    for body, kind in [
        ('lemma demand_goal: "initContext = initContext \\<and> True"\napply (rule conjI)', "partial"),
        ('lemma demand_err: "True"\nby (rule pm_missing_fact_test)', "undefined_fact"),
    ]:
        start = len(events())
        check = subprocess.run(["./pm", "probe", "--raw", "--purpose", "helper", "--target", "c0001"],
                               input=body, capture_output=True, text=True, env=env, timeout=60)
        receipt = events()[start:]
        assert check.returncode == 1 and receipt[-1]["event_type"] == "knowledge_demand", (check, receipt)
        demand = receipt[-1]
        assert demand["kind"] == kind and demand["actionable"], (check, demand)
        assert demand["probe_event_id"] == receipt[-2]["event_id"]
        hits = json.loads(subprocess.check_output(["./pm", "find", "--from-probe", demand["probe_id"]],
                                                   env=env, text=True, timeout=15))
        if kind == "partial":
            assert any(h["name"].endswith("initContext_def") for h in hits), (check, hits)
        after = events()[start+len(receipt):]
        assert [e["event_type"] for e in after] == ["knowledge_ranked", "retrieved"], after
        assert after[1]["ranking_id"] == after[0]["event_id"] and after[1]["demand_id"] == demand["event_id"]
        assert not Path("state/refine/selected.json").exists()
        print("Isabelle demand", kind, "returned", [h["name"] for h in hits], "without another Probe")


if __name__ == "__main__" and sys.argv[1:] == ["--native"]:
    native_cases()
