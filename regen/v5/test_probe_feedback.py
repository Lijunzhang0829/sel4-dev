"""Probe command and checkpoint evidence, with native cases in step-cache-smoke.sh."""
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


class ProbeFeedback(unittest.TestCase):
    def replay(self, records, *, replace=False):
        """Feed the CLI a response from a local fixture, including the real generation lock."""
        from .test_capacity import held
        from .work import native
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        lane = root / "state/probe"
        lane.mkdir(parents=True)
        (lane / "generation").write_text("original")
        (lane / "server.log").touch()

        def respond(source, target):
            run = source.parent.name
            response = "PROBE_START {run}\n" + records + "PROBE_ERROR Timeout after 10s\nPROBE_DONE {run}\n"
            (lane / "server.log").write_text(response.format(run=run))
            if replace:
                (lane / "generation").write_text("replacement")

        with patch.dict(sys.modules, native=native):
            main = runpy.run_path(str(Path(__file__).parent / "work/probe"))["main"]
        out, err = io.TextIOWrapper(io.BytesIO(), write_through=True), io.StringIO()
        with held(lane / "server.lock"), patch.dict(main.__globals__, ROOT=root, Inventory=object), \
                patch.object(native.tr, "ROOT", root), patch("os.link", respond), \
                patch.object(sys, "argv", ["probe", "--raw", "--step-cache"]), \
                patch.object(sys, "stdout", out), patch.object(sys, "stderr", err), \
                patch.object(sys, "stdin", io.StringIO('lemma a: "True"\napply simp\ndone')):
            self.assertEqual(main(), 1)
        self.assertIn(b"PROBE_ERROR Timeout", out.buffer.getvalue())
        self.assertNotIn(b"PROBE_COMMAND", out.buffer.getvalue())
        event = json.loads((root / "state/timeline.jsonl").read_text().splitlines()[-1])
        self.assertEqual(event["event_type"], "probe_finished")
        self.assertTrue(event["ml_timeout"])
        self.assertFalse(event["publishable"])
        return event, err.getvalue()

    def test_delta_is_bound_to_the_observed_transition(self):
        row, message = self.replay("PROBE_BODY {run} 0.00\nPROBE_PROGRESS {run} body 0 0 timeout\n"
                                   "PROBE_COMMAND {run} last body 0 2 2 1 1 apply\n"
                                   "PROBE_DELTA other 1 0 0\nPROBE_DELTA {run} 0 1 1\n"
                                   "PROBE_DELTA {run} 1 1 1\n")
        self.assertEqual(row["goal_delta"], dict(unchanged=0, removed=1, new=1))
        self.assertIn("unchanged 0, removed 1, new 1", message)

    def test_legacy_timeout_does_not_invent_location_or_checkpoint(self):
        row, message = self.replay("PROBE_BODY {run} 0.000\nPROBE_STEP {run} saves 3\n"
                                   "PROBE_COMMAND other active body 0 3 3 1 - done\n")
        self.assertEqual(row["timeout_stage"], "body")
        self.assertIsNone(row["active_command"])
        self.assertEqual(row["resumable_commands"], 0)
        self.assertIn("no confirmed checkpoint", message)

    def test_restart_invalidates_resume_but_keeps_diagnostic(self):
        response = ("PROBE_BODY {run} 0.000\nPROBE_STEP {run} resumed 2\n"
                    "PROBE_PROGRESS {run} body 0 2 timeout\n"
                    "PROBE_COMMAND {run} last body 0 2 2 - 0 apply\n"
                    "PROBE_COMMAND {run} active body 0 3 3 0 - done\n")
        for replaced in (False, True):
            row, message = self.replay(response, replace=replaced)
            self.assertEqual(row["resumable_commands"], 0 if replaced else 2)
            self.assertEqual(row["last_completed_command"]["goals_after"], 0)
            self.assertIsNone(row["active_command"]["goals_after"])
            self.assertIn("resumed at body #2 apply", message)
            self.assertEqual("no confirmed checkpoint" in message, replaced)


def native_cases():
    def check(body, *opts, expected="error"):
        p = subprocess.run(["./pm", "probe", *opts, "c0001"], input=body, text=True,
                           capture_output=True, timeout=60)
        row = json.loads(Path("state/probe/probes.jsonl").read_text().splitlines()[-1])
        assert row["status"] == expected and p.returncode == int(expected != "finished"), (p, row)
        assert not row["publishable"] and "PROBE_COMMAND " not in p.stdout
        assert "PROBE_PROGRESS " not in p.stdout and "PROBE_PROGRESS " in Path(row["diagnostic"]).read_text()
        if row["ml_timeout"]:
            assert "PROBE_ERROR Timeout" in p.stdout and "timeout in " in p.stderr, p
            print(p.stderr.strip())
        return row

    # Two normal short requests, each interrupted by the actual 10s timeout.
    sleep = "OS.Process.sleep (Time.fromSeconds 20)"
    Path("ready").write_text('lemma pm_feedback: "True" by simp')
    Path("slow").write_text('thm TrueI\n\nML \\<open>' + sleep + '\\<close>')
    prefix = ["--prefix", "ready", "--prefix", "slow"]
    row = check("by simp", *prefix)
    assert row["ml_timeout"] and row["timeout_stage"] == "prefix" and row["timeout_segment"] == 2, row
    assert not row["body_started"] and row["resumable_segments"] == 1 and not row["resumable_commands"]
    assert row["last_completed_command"]["name"] == "thm"
    assert row["active_command"]["name"] == "ML" and row["active_command"]["line"] == 3

    Path("slow").write_text('lemma pm_now_fast: "True" by simp')
    body = "(* command in comment: done *)\napply (rule conjI)\napply (rule TrueI)\n"
    row = check(body + "apply (tactic \\<open>(" + sleep + "; all_tac)\\<close>)", *prefix)
    assert row["ml_timeout"] and row["timeout_stage"] == "body" and row["body_started"], row
    assert row["resumed_segments"] == 1 and row["resumable_segments"] == 2
    assert row["resumable_commands"] == 3 and row["commands_barrier"] == 4
    last, active = row["last_completed_command"], row["active_command"]
    assert row["goal_delta"] == dict(unchanged=1, removed=1, new=0), row
    assert last["index"] == 3 and last["goals_before"] == 2 and last["goals_after"] == 1, last
    assert active == dict(stage="body", segment=None, index=4, name="apply", line=5,
                          file_line=4, goals_before=1, goals_after=None), active
    split = check("apply (rule conjI)\napply (rule missing_fact)", *prefix, "--no-step-cache")
    assert split["goal_delta"] == dict(unchanged=0, removed=1, new=2), split
    fixed = check(body + "apply (rule TrueI) done", *prefix, expected="finished")
    assert fixed["resumed_segments"] == 2 and fixed["commands_resumed"] == 3
    assert not fixed["active_command"] and not fixed["timeout_stage"]
    assert fixed["checker_id"] == row["checker_id"]
    # A successful command beyond the diagnostic barrier is not a checkpoint.
    bad = body + "thm TrueI\napply (rule missing_fact)"
    row = check(bad, *prefix)
    assert not row["ml_timeout"] and row["last_completed_command"]["name"] == "thm", row
    assert row["resumable_commands"] == 3 and row["active_command"]["index"] == 5
    plain = check(bad, *prefix, "--no-step-cache")
    assert plain["active_command"] == row["active_command"] and plain["resumable_commands"] == 0
    print("prefix and body timeout / retry / uncached feedback passed")


if __name__ == "__main__" and sys.argv[1:] == ["--native"]:
    native_cases()
