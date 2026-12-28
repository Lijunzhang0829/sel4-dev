"""Offline tests of the evidence rules and real staged CLI receipts."""
import json
import os
import unittest
from unittest.mock import patch

from . import test_workflow as fixture
from .analysis import fragments
from .analysis.archive import sha, unique, Clock
from .analysis.model import Report, index, provider_owners
from .knowledge import _digest
from .test_workflow import candidate
from .work.usage_examples import declaration_hashes


class Evidence(unittest.TestCase):
    def test_restore_idempotence_and_conflicts(self):
        e = dict(event_id="1", campaign_id="x")
        self.assertEqual(unique([e, dict(e)], "x"), [e])
        with self.assertRaises(ValueError):
            unique([e, dict(e, agent_id="other")], "x")
        with self.assertRaises(ValueError):
            unique([e], "y")
        tx = dict(e, event_type="selection_committed", tx_id="tx", after="a")
        self.assertEqual(unique([tx, dict(tx, event_id="2")], "x"), [tx])
        with self.assertRaises(ValueError):
            unique([tx, dict(tx, event_id="2", after="b")], "x")

    def test_active_clock_excludes_gap(self):
        clock = Clock(dict(started_at="1970-01-01T00:02:00Z", consumed_seconds=10,
                           original_started_at="1970-01-01T00:00:00Z",
                           budget_seconds=50, remaining_seconds=30))
        self.assertEqual([clock(dict(utc_ns=t*10**9)) for t in [4, 60, 123, 132]], [4, None, 13, None])

    def test_provider_before_assignment_and_missing_history(self):
        plan = dict(event_type="board_plan", seq=1, plan_hash=_digest({"t":"a"}))
        need = dict(event_type="board_need", provider="t", seq=2, event_id="x")
        moved = dict(event_type="board_assign", target_ids=["t"], seq=3, previous="a")
        self.assertEqual(provider_owners([plan, moved, need], {"t":"b"}), {"x":"a"})
        self.assertEqual(provider_owners([need, moved], {"t":"b"}), {})

    def test_split_delivery_and_changed_bytes(self):
        first = 'lemma a: "True" by simp'
        last = 'lemma b: "True" by simp'
        raw = (first+"\n"+last).encode()
        e = dict(file_hash=sha(raw), declaration_hashes=declaration_hashes(raw.decode()))
        def retained(aux, body=raw):
            item = dict(candidate(), aux=aux)
            return fragments.retention(e, body, item, "x", fragments.blocks(item))
        self.assertEqual(retained(raw.decode())["match"], "whole")
        split = first+'\nlemma middle: "True" by simp\n'+last
        self.assertEqual(len(retained(split, None)["matching_blocks"]), 2)
        self.assertEqual(retained(split)["match"], "declarations")
        self.assertIsNone(retained("(* "+raw.decode()+" *)")["match"])
        self.assertIsNone(retained(first+" add: x")["match"])
        with self.assertRaises(ValueError):
            retained(split, b"modified")

    def test_partial_and_stale_selections_fail_closed(self):
        item = candidate()
        common = dict(native_run_id="r", operation="check-batch", target_ids=["a", "b"])
        started = dict(common, event_type="native_started")
        finished = dict(common, event_type="native_finished", status="partial", verified=["a"])
        commit = dict(common, event_type="selection_committed", removed=[], replaced=[], added=["a"],
                      versions={"a":_digest(item)})
        rows = [started, finished, commit]
        self.assertEqual(index(rows, {"a":item})["a"]["submit"], 0)
        with self.assertRaises(ValueError):
            index(rows, {"a":candidate(proof="other")})
        with self.assertRaises(ValueError):
            index([started, dict(finished, verified=["b"]), commit], {"a":item})


class Staged(unittest.TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm
    batch = fixture.Workflow.batch
    commit = fixture.Workflow.commit

    def events(self):
        return list(map(json.loads, (self.work/"state/timeline.jsonl").read_text().splitlines()))

    def report(self, events):
        selected = json.loads((self.home/"selected.json").read_bytes())
        contracts = {c["id"]:c for c in json.loads(self.source.read_bytes())["contracts"]}
        return Report(events=events, selected=selected, contracts=contracts, owners={}, groups={},
                      clock=lambda e:0, work=self.work, provenance={}).run()

    def test_read_and_multiple_cross_target_receipts(self):
        with patch.dict(os.environ, PM_AGENT="helper", CODEX_THREAD_ID="h"):
            self.commit({"c0001":candidate()})
            refs = [self.pm("exchange", "send", "c0001", "main") for _ in range(2)]
        with patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="a"):
            for ref in refs:
                self.pm("exchange", "receive", "c0002", "helper", "--ref", ref)
            self.pm("show", "c0001", "--target", "c0002")
            self.pm("decision", "c0002", "c0001", "import", "--source", "direct_message",
                    "--ref", refs[0], "--ref", refs[1], "--ref", refs[0])
            self.commit({"c0002":candidate("c0001", proof="by (rule demo_1)")})
        events = self.events()
        report = self.report(events)
        self.assertEqual(report["summary"]["counts"]["paired_only_across_targets"], 2)
        decision, = report["decisions"]
        self.assertEqual(len(decision["paired_messages"]), 2)
        self.assertEqual(decision["grade"], "E2")
        self.assertTrue(decision["version_bound_import"])
        self.assertEqual(report["summary"]["choices"]["import"]["version_bound_import"], 1)
        read, = [e for e in events if e["event_type"] == "provider_read"]
        self.assertIn(read["event_id"], decision["receipts"])
        flow, = report["flow"]
        self.assertEqual(flow["matching_reads"], [read["event_id"]])
        self.assertEqual(report["summary"]["groups"]["all"]["named_after_library"], 0)
        read["version"] = "obsolete"
        self.assertFalse(self.report(events)["flow"][0]["matching_reads"])

    def test_joint_proof_requires_target_bound_receipt_before_submission(self):
        file = self.work/"contribution.thy"
        file.write_text('lemma contributed: "True" by simp\n')
        with patch.dict(os.environ, PM_AGENT="helper", CODEX_THREAD_ID="h"):
            self.pm("artifact", "offer", "c0001", file)
        with patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m"):
            self.pm("artifact", "read", "c0001", file)
            both = dict(candidate(), aux=file.read_text())
            self.commit({"c0001":both, "c0002":both})
        events = self.events()
        # No file is present in a role directory. Only the new hashes survive.
        report = self.report(events)
        self.assertEqual([g["id"] for g in report["targets"] if g.get("joint_text")], ["c0001"])
        read, = [e for e in events if e["event_type"] == "proof_file" and e["action"] == "read"]
        events.remove(read)
        self.assertEqual(self.report(events+[read])["artifacts"], [])
