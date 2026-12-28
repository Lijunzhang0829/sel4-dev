"""Staged regression tests for direct Proof Library queries and raw Probe evidence."""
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
    from .work import native


class RetrievalCLI(unittest.TestCase):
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
        with patch.dict(sys.modules, native=native), \
                patch.object(native.tr, "ROOT", self.work), patch.object(native, "ROOT", self.work), \
                patch.object(sys, "argv", argv), held(self.lane / "server.lock"), \
                patch("os.link", reply), patch.object(sys, "stdout", out), patch.object(sys, "stderr", io.StringIO()), \
                patch.object(sys, "stdin", io.StringIO('lemma demo: "secretData"\nby simp')):
            main = runpy.run_path(str(self.work/"probe"))["main"]
            with patch.dict(main.__globals__, Inventory=lambda: native.Inventory(True)):
                self.assertEqual(main(), 1)
        self.assertNotIn(b"demoSymbol_def", out.buffer.getvalue())
        return out.buffer.getvalue().split()[0].decode()

    def test_probe_diagnostic_stays_available_without_lookup_or_prediction(self):
        pid = self.probe()
        raw = self.lane / pid
        self.assertIn("demoSymbol", (raw / "diagnostic.log").read_text())
        self.assertIn("secretData", (raw / "input").read_text())
        self.assertEqual(self.events()[-1]["event_type"], "probe_finished")
        self.assertEqual(self.events()[-1]["probe_id"], pid)
        self.assertEqual(self.events()[-1]["diagnostic_hash"],
                         native.digest((raw/"diagnostic.log").read_bytes()))
        self.assertFalse(any(e["event_type"].startswith("knowledge_")
                             or e["event_type"] == "retrieved" for e in self.events()))
        self.assertFalse((self.home/"demands").exists())

    def test_removed_options_and_modules_are_not_staged(self):
        for name in ("knowledge_demand.py", "knowledge_graph.py"):
            self.assertFalse((self.work/name).exists())
        for name in ("PROMPT.md","CONTINUE.txt"):
            prompt = (self.stage/"task"/name).read_text()
            self.assertNotIn("--from-probe", prompt)
            self.assertNotIn("--intent", prompt)
        self.pm("find", "--from-probe", "a"*32, fail=True)
        self.pm("find", "shared", "--target", "c0004", "--intent", "reuse", fail=True)

    def test_upgrade_excludes_old_tools_but_exact_keeps_them(self):
        from .restore import stage_work, upgrade_lookup_prompt
        for name in ("knowledge_demand.py","knowledge_graph.py"):
            (self.work/name).write_text("archived")
        for exact in (False,True):
            dest = self.base/str(exact)
            stage_work(self.stage, dest, {}, exact=exact)
            for name in ("knowledge_demand.py","knowledge_graph.py"):
                self.assertEqual((dest/"work"/name).exists(),exact)
            self.assertTrue((dest/"work"/"knowledge_events.py").is_file())
        prompt = ("Intro\nIf a failed or unfinished proof or helper Probe leaves an unclear goal or missing\n"
                  "fact, use ./pm find --from-probe PROBE_ID --target ID when PM_KNOWLEDGE_DEMAND\n"
                  "Check --intent reuse.\nFor known names use ./pm find --fact NAME first.\nContinue.\n")
        self.assertEqual(upgrade_lookup_prompt(prompt),
                         "Intro\nFor known names use ./pm find --fact NAME first.\nContinue.\n")
        fresh = (self.stage/"task/PROMPT.md").read_text()
        self.assertEqual(upgrade_lookup_prompt(fresh),fresh)

    def test_legacy_environment_cannot_change_results_or_start_graph(self):
        fixture.Workflow.commit(self, {
            "c0001": dict(fixture.candidate(), aux='lemma fetch_first: "True" by simp'),
            "c0002": dict(fixture.candidate(), aux='lemma fetch_second: "True" by simp'),
            "c0003": fixture.candidate("c0002", proof="by (rule fetch_second)")})
        args = ["find", "fetch", "--target", "c0004", "--limit", "1", "--receipt"]
        first = json.loads(self.pm(*args))
        with patch.dict(os.environ, PM_REPOSITORY_RANKING="off"):
            self.assertEqual(first["result"], json.loads(self.pm(*args))["result"])
        self.assertEqual(first["result"][0]["name"], "fetch_first")
        events = self.events()[-2:]
        self.assertEqual([e["event_type"] for e in events], ["retrieved", "retrieved"])
        self.assertEqual(events[0]["event_id"], first["retrieval_id"])
        self.assertEqual(events[0]["limit"], 1)
        self.assertGreater(events[0]["output_bytes"], 0)
        self.assertNotIn("ranking_id",events[0])
        self.assertFalse((self.home/"knowledge-graph.json").exists())
        self.assertFalse((self.home/"exposure").exists())


def native_cases():
    timeline = Path("state/timeline.jsonl")
    env = dict(os.environ, PM_ATTEMPT="explicit", CODEX_THREAD_ID="library-native")
    check = subprocess.run(["./pm", "probe", "--raw", "--purpose", "helper", "--target", "c0001"],
                           input='lemma test_err: "True"\nby (rule pm_missing_fact_test)',
                           capture_output=True, text=True, env=env, timeout=60)
    last = json.loads(timeline.read_text().splitlines()[-1])
    assert check.returncode == 1 and last["event_type"] == "probe_finished", (check, last)
    assert "pm_missing_fact_test" in Path(last["diagnostic"]).read_text()
    output = json.loads(subprocess.check_output(["./pm", "find", "--fact", "initContext_def",
                                                "--target", "c0001", "--receipt"], env=env, text=True, timeout=15))
    assert output["result"]["results"][0]["status"] == "indexed", output
    last = json.loads(timeline.read_text().splitlines()[-1])
    assert last["event_type"] == "retrieved" and last["event_id"] == output["retrieval_id"]
    assert not Path("state/refine/selected.json").exists()
    print("Raw diagnostic and explicit foundation lookup passed")


if __name__ == "__main__" and sys.argv[1:] == ["--native"]:
    native_cases()
