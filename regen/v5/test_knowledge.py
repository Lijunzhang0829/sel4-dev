import json
import os
import unittest
from unittest.mock import patch

from . import test_workflow as fixture
from .knowledge import analyze
from .test_workflow import candidate


class Knowledge(unittest.TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm
    commit = fixture.Workflow.commit
    batch = fixture.Workflow.batch

    def events(self):
        return [json.loads(line) for line in (self.work/"state/timeline.jsonl").read_text().splitlines()]

    def test_queue_and_replacement(self):
        self.commit({"c0001":candidate()})
        with patch.dict(os.environ, CODEX_THREAD_ID="origin", PM_ATTEMPT="one"):
            self.pm("find", "demo", "--target", "c0002")
            self.pm("decision", "c0002", "c0001", "reject", "--source", "local_context")
            self.pm("decision", "c0002", "c0001", "import", "--source", "library_retrieval",
                    "--source", "direct_message", "--ref", "private-reference")
            self.pm("decision", "c0002", "-", "local", "--source", "local_context")
            path = self.base/"batch.json"
            path.write_text(json.dumps({"c0002":candidate("c0001")}))
            self.pm("submit", path)
        with patch.dict(os.environ, CODEX_THREAD_ID="worker"):
            self.pm("worker", "--once", "--floor-gib", "0")
        events = self.events()
        self.assertNotIn("private-reference", str(events))
        report = analyze(events+events)
        self.assertTrue(report["rows"][0]["superseded"])
        self.assertEqual(report["rows"][1]["observed"], ["retrieved"])
        self.assertEqual(report["direct_edges_by_declared_source"], {"direct_message+library_retrieval":1})
        self.pm("accept", self.batch({"c0001":candidate(proof="by auto")}), "--replace")
        report = analyze(self.events())
        self.assertFalse(report["rows"][1]["outcomes"][0]["current"])
        self.assertEqual(report["logged_direct_edges"], 0)

    def test_library(self):
        lib = dict(aux='lemma shared: "True" by simp', imports=[], arch=False)
        self.commit({"c0001":dict(candidate(),libraries=[lib])})
        name = json.loads(self.pm("find","shared"))[0]["id"]
        with patch.dict(os.environ, CODEX_THREAD_ID="a", PM_ATTEMPT=""):
            self.pm("decision","c0002",name,"import","--source","library_retrieval",fail=True)
        with patch.dict(os.environ, CODEX_THREAD_ID="a", PM_ATTEMPT="two"):
            self.pm("get-library",name,"--target","c0002")
            self.pm("decision","c0002",name,"import","--source","library_retrieval","--name","shared")
            self.commit({"c0002":dict(candidate(),libraries=[lib])})
        report = analyze(self.events())
        self.assertEqual(report["rows"][0]["observed"], ["library_read"])
        self.assertEqual(report["direct_edges_by_kind_and_source"],
                         {"existing_library":{"library_retrieval":1},"new_library":{"unknown":1}})
        self.assertEqual(report["direct_edges_by_declared_source"], {"library_retrieval":1,"unknown":1})

    def test_partial_and_ambiguity(self):
        events = []
        def emit(kind, **kw):
            events.append(dict(event_type=kind, event_id=str(len(events)), **kw))
        actor = dict(thread_id="a", attempt_id="x")
        emit("probe_finished", **actor, logical_target="a",status="finished")
        for t in "ab":
            emit("helper_decision", **actor, target_ids=[t], provider="p", choice="import",
                 version="old", knowledge_sources=["isabelle_query" if t=="a" else "shared_file"])
        emit("native_started", **actor, target_ids=["a","b"], native_run_id="r",operation="check-batch")
        emit("native_finished", native_run_id="r",status="partial",verified=["a"])
        emit("selection_committed",native_run_id="r",added=["a"],removed=[],replaced=[],
             direct_dependencies={"a":{"p":"new"}})
        report = analyze(events)
        self.assertEqual(report["rows"][0]["observed"], ["probe_finished"])
        self.assertEqual(report["rows"][1]["outcomes"][0]["verification"], "unverified")
        self.assertEqual(report["direct_edges_by_declared_source"], {"unknown":1})
        emit("native_started", **actor,target_ids=["a"],native_run_id="s",operation="check")
        self.assertEqual(analyze(events)["rows"][0]["link"], "ambiguous_attempt")
