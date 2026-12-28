"""Tests for the offline shared proof file screening report."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("channel_audit", Path(__file__).with_name("channel_audit.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ChannelAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.stage = Path(temp.name)
        (self.stage / "log").mkdir()
        (self.stage / "home-location").write_text("agent-home\n")
        self.home = self.stage / "agent-home/.codex"
        self.home.mkdir(parents=True)
        self.event("board_plan", "a", "alpha", workers=["alpha", "beta"])
        self.event("board_view", "b", "beta")

    def event(self, kind, thread="a", role="alpha", **fields):
        path = self.stage / "log/timeline.jsonl"
        with path.open("a") as f:
            row = dict(event_id=str(f.tell()), event_type=kind, thread_id=thread, agent_id=role, **fields)
            f.write(json.dumps(row) + "\n")

    def rollout(self, thread, *items, archived=False):
        directory = self.home / ("archived_sessions" if archived else "sessions")
        directory.mkdir(exist_ok=True)
        path = directory / ("rollout-" + thread + ".jsonl")
        with path.open("w") as f:
            f.write(json.dumps(dict(type="session_meta", payload=dict(id=thread))) + "\n")
            for i, item in enumerate(items):
                item = dict(call_id=f"private-call-{thread}-{i}", **item)
                f.write(json.dumps(dict(type="response_item", payload=item)) + "\n")
        return path

    def test_mentions_receipts_archives_and_privacy(self):
        self.event("proof_file", action="read")
        self.event("peer_exchange", action="receive")
        self.event("helper_decision", knowledge_sources=["shared_file", "direct_message"])
        self.event("draft_read")
        self.rollout("a", dict(type="custom_tool_call", name="exec", input="cat /work/beta/private-fragment"),
                     dict(type="function_call", name="send_message", arguments="private-message"))
        self.rollout("b", dict(type="function_call", name="functions.exec_command",
                               arguments=json.dumps(dict(cmd="./pm artifact read c0001 F", workdir="alpha/sub"))),
                     archived=True)
        result = module.audit(self.stage)
        self.assertEqual(result["status"], "signals_observed")
        self.assertEqual(result["coverage"]["scanned_threads"], 2)
        self.assertEqual(result["tool_inputs"], {
            "exec": 1, "exec_command": 1, "native_send_message": 1, "peer_path_mentions": 2,
            "peer_path_without_artifact": 1, "artifact_mentions": 1,
        })
        for key in ("proof_file_read", "peer_exchange_receive", "helper_decision_shared_file", "draft_read"):
            self.assertEqual(result["timeline"][key], 1)
        self.assertNotIn("private-", json.dumps(result))
        self.assertTrue(result["samples"]["tool_calls"])

    def test_unmapped_session_requires_review(self):
        for tid in ("a", "b", "unmapped"):
            self.rollout(tid, dict(type="custom_tool_call", name="exec", input="pwd"))
        result = module.audit(self.stage)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["issues"]["session_without_role"], 1)

    def test_missing_or_empty_session_does_not_pass(self):
        self.rollout("a", dict(type="custom_tool_call", name="exec", input="cat alpha/aux"))
        result = module.audit(self.stage)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["issues"]["missing_sessions"], 1)
        self.rollout("b")
        result = module.audit(self.stage)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["issues"]["sessions_without_exec"], 1)

    def test_own_files_and_separate_board_channel(self):
        self.event("board_share")
        self.rollout("a", dict(type="custom_tool_call", name="exec", input="cat alpha/aux"))
        self.rollout("b", dict(type="function_call", name="exec_command", arguments=dict(cmd="cat beta/work")))
        result = module.audit(self.stage, self.home)
        self.assertEqual(result["status"], "no_signal_observed")
        self.assertEqual(result["timeline"]["board_share"], 1)
        self.assertEqual(result["tool_inputs"]["peer_path_mentions"], 0)
        self.event("proof_file", action="offer")
        self.assertEqual(module.audit(self.stage)["status"], "signals_observed")

    def test_broken_input_and_role_conflict(self):
        self.rollout("a", dict(type="function_call", name="exec_command", arguments="{"))
        self.event("board_view", "b", "gamma")
        result = module.audit(self.stage)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["issues"]["malformed_exec_command"], 1)
        self.assertEqual(result["issues"]["ambiguous_or_missing_role"], 1)


if __name__ == "__main__":
    unittest.main()
