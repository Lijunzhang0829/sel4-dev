"""Offline tests for explicit prediction receipts, independent of the prover."""
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from . import test_workflow as fixture
from .knowledge import analyze
from .work import knowledge_events, pmtrace


def trace():
    owner = dict(thread_id="one", target_ids=["c0002"])
    feedback = dict(owner, attempt_id="first", logical_target="c0002", probe_id="p", status="partial")
    candidate = dict(owner, attempt_id="revised")
    query = dict(candidate, producer="find", policy="on", intent="repair", query_hash="query",
                 demand_id="d", source_probe_id="p")
    hit = dict(id="c0001", name="shared", version="v", hit_id="h", origin="generated", backend="catalog")
    return [
        dict(feedback, event_type="probe_finished", event_id="source", target_ids=["context"]),
        dict(feedback, event_type="knowledge_demand", event_id="d", probe_event_id="source",
             kind="definition", actionable=True),
        dict(query, event_type="knowledge_ranked", event_id="rank", status="ranked",
             changed=True, would_change=True, returned=1),
        dict(query, event_type="retrieved", event_id="lookup", ranking_id="rank", hits=[hit]),
        dict(candidate, event_type="helper_decision", event_id="choice", hit_id="h",
             provider="c0001", name="shared", version="v", choice="reject"),
        dict(candidate, event_type="native_started", event_id="start", native_run_id="r", operation="check"),
        dict(event_type="native_finished", event_id="end", native_run_id="r", status="passed"),
        dict(event_type="selection_committed", event_id="commit", native_run_id="r", added=["c0002"],
             removed=[], replaced=[], direct_dependencies={"c0002":{}}),
    ]


class PredictionAudit(unittest.TestCase):
    def test_explicit_cross_attempt_feedback_and_negative_choice(self):
        events = trace()
        report = analyze(iter(events + events))
        summary = report["prediction"]
        self.assertEqual([summary[k] for k in ("demands", "actionable", "rankings", "changed", "retrieved")],
                         [1, 1, 1, 1, 1])
        for key in ("probe_links", "demand_links", "ranking_links"):
            self.assertEqual(summary[key], {"linked":1})
        detail = report["rows"][0]["prediction"]
        self.assertEqual([detail[k] for k in ("probe_event_id", "source_probe_id", "demand_id",
                                              "ranking_id", "retrieval_id")], ["source", "p", "d", "rank", "lookup"])
        self.assertEqual(summary["demand_decisions_by_choice"], {"reject":1})
        self.assertEqual(summary["ranked_verifications_by_choice"], {"reject/passed":1})
        self.assertEqual(summary["ranked_verified_current_targets_by_choice"], {"reject":1})
        self.assertEqual(report["logged_direct_edges"], 0)

    def test_links_require_prior_receipts_and_matching_scope(self):
        for i, key, changes in [
            (0, "probe_links", dict(probe_id="other", logical_target="other", status="error", request_hash="other")),
            (1, "demand_links", dict(thread_id="other", logical_target="other", probe_id="other", signal_hash="other")),
            (2, "ranking_links", dict(thread_id="other", attempt_id="other", target_ids=["other"],
                                      producer="other", intent="other", demand_id="other", policy="off",
                                      source_probe_id="other", query_hash="other", origin_filter="base", returned=0)),
        ]:
            events = trace()
            events[i], events[i+1] = events[i+1], events[i]
            summary = analyze(events)["prediction"]
            self.assertEqual(summary[key], {"missing":1})
            self.assertEqual(summary["demand_decisions_by_choice"], {})
            for field, value in changes.items():
                with self.subTest(parent=i, field=field):
                    events = trace()
                    events[i][field] = value
                    summary = analyze(events)["prediction"]
                    self.assertEqual(summary[key], {"mismatch":1})
                    self.assertEqual(summary["demand_decisions_by_choice"], {})
                    if i == 2:
                        self.assertEqual(summary["rankings_without_retrieval"], 1)
                        self.assertEqual(summary["ranked_decisions_by_choice"], {})

    def test_repeated_hits_are_not_request_ids(self):
        events = trace()
        events.insert(4, dict(events[3], event_id="again", ranking_id=None))
        report = analyze(events)
        self.assertEqual(report["decisions_by_matched_origin_backend"], {"generated/catalog":1})
        self.assertEqual(report["rows"][0]["prediction"]["retrieval_ids"], ["lookup", "again"])
        self.assertEqual(report["prediction"]["ambiguous_hit_references"], 1)
        self.assertEqual(report["prediction"]["ranked_verifications_by_choice"], {})

    def test_no_decision_link_without_explicit_matching_hit(self):
        for change in (dict(hit_id=None), dict(provider="c0003"), dict(version="old"),
                       dict(attempt_id="first"), dict(thread_id="other")):
            with self.subTest(change=change):
                events = trace()
                events[4].update(change)
                report = analyze(events)
                self.assertNotIn("prediction", report["rows"][0])
                self.assertEqual(report["prediction"]["ranked_decisions_by_choice"], {})
                if not change.get("hit_id", True):
                    self.assertEqual(report["rows"][0]["observed"], ["retrieved"])

    def test_unranked_empty_and_shadow_searches(self):
        rank, request = trace()[2:4]
        for event in (rank, request):
            event.update(demand_id=None, source_probe_id=None, policy="shadow")
        rank.update(returned=0, changed=False)
        request.update(hits=[])
        summary = analyze([rank, request, dict(event_id="legacy", event_type="retrieved", hits=[])])["prediction"]
        self.assertEqual(summary["demand_links"], {"absent":1})
        self.assertEqual(summary["ranking_links"], {"absent":1, "linked":1})
        self.assertEqual((summary["policies"], summary["changed"], summary["would_change"]),
                         ({"shadow":1}, 0, 1))

    def test_only_surviving_decisions_and_known_outcomes(self):
        events = trace()
        events.insert(5, dict(events[4], event_id="revised-choice", choice="template"))
        summary = analyze(events)["prediction"]
        self.assertEqual(summary["ranked_decisions_by_choice"], {"reject":1, "template":1})
        self.assertEqual(summary["ranked_verifications_by_choice"], {"template/passed":1})
        self.assertEqual(analyze(events[:-2])["prediction"]["ranked_verifications_by_choice"], {})
        events.append(dict(events[-1], event_id="revoke", removed=["c0002"], added=[]))
        self.assertEqual(analyze(events)["prediction"]["ranked_verified_current_targets_by_choice"], {})


class PredictionCLI(unittest.TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm
    commit = fixture.Workflow.commit
    batch = fixture.Workflow.batch

    @patch.dict(os.environ, CODEX_THREAD_ID="owner", PM_KNOWLEDGE_DEMAND="on", PM_REPOSITORY_RANKING="on")
    def test_from_probe_across_attempts(self):
        self.commit({"c0001":dict(fixture.candidate(), aux='lemma shared: "True" by simp')})
        run, body = "a"*32, "by (rule shared)"
        log = f'PROBE_ERROR Undefined fact: "shared"\nPROBE_DONE {run}\n'.encode()
        folder = self.work / "state/probe" / run
        folder.mkdir(parents=True)
        (folder / "input").write_text(run + "S1" + body)
        (folder / "diagnostic.log").write_bytes(log)
        meta = dict(probe_id=run, probe_purpose="proof", attempt_id="first", logical_target="c0002",
                    lane="probe", context_hash=pmtrace.fingerprint(["1", []]),
                    request_hash=pmtrace.fingerprint(["1", [], body]))
        with patch.object(pmtrace, "ROOT", self.work):
            source = pmtrace.emit("probe_finished", status="error", **meta)
            knowledge_events.record(SimpleNamespace(home=self.home), meta, "error", body, log, source, True)
        with patch.dict(os.environ, PM_ATTEMPT="next"):
            hits = json.loads(self.pm("find", "--from-probe", run, "--origin", "generated"))
            hit = next(h for h in hits if h["name"] == "shared")
            self.pm("decision", "c0002", "c0001", "reject", "--name", "shared", "--hit", hit["hit_id"])
        with (self.work / "state/timeline.jsonl").open() as stream:
            report = analyze(map(json.loads, stream))
        self.assertEqual(report["prediction"]["demand_decisions_by_choice"], {"reject":1})
        self.assertEqual(report["rows"][0]["prediction"]["probe_event_id"], source)

    def test_real_retrieval_receipt_and_synthetic_check(self):
        self.commit({"c0001":dict(fixture.candidate(), aux='lemma shared: "True" by simp')})
        with patch.dict(os.environ, CODEX_THREAD_ID="owner", PM_ATTEMPT="revised", PM_REPOSITORY_RANKING="shadow"):
            results = json.loads(self.pm("find", "shared", "--target", "c0002"))
            hit = next(h for h in results if h["name"] == "shared")
            self.pm("decision", "c0002", "c0001", "import", "--name", "shared",
                    "--source", "library_retrieval", "--hit", hit["hit_id"])
            self.commit({"c0002":fixture.candidate("c0001")})
        with (self.work / "state/timeline.jsonl").open() as stream:
            report = analyze(map(json.loads, stream))
        self.assertEqual(report["prediction"]["ranking_links"], {"linked":1})
        self.assertEqual(report["prediction"]["ranked_verified_current_targets_by_choice"], {"import":1})
        self.assertEqual(report["rows"][0]["prediction"]["policy"], "shadow")
        self.assertEqual(report["direct_edges_by_declared_source"], {"library_retrieval":1})
