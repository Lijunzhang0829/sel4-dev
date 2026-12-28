"""Interaction between find receipts, explicit choices and frozen selections."""
import json
import os
import unittest
from unittest.mock import patch

from . import test_workflow as fixture
from . import test_proof_library as library
from .knowledge import analyze, _digest
from .test_prediction_audit import trace


class CrossAttemptAudit(unittest.TestCase):
    def test_explicit_receipt_disambiguates_even_after_a_repeat(self):
        for same_attempt in (True, False):
            events = trace()
            events.insert(4, dict(events[3], event_id="again", ranking_id=None))
            for item in events[5:7]:
                if not same_attempt:
                    item["attempt_id"] = "next"
            events[5]["retrieval_id"] = "lookup"
            report = analyze(events + events)
            row = report["rows"][0]
            self.assertEqual(row["receipt_link"],"same_attempt" if same_attempt else "cross_attempt")
            self.assertEqual(report["prediction"]["demand_decisions_by_choice"],
                             {"reject":1} if same_attempt else {})
            if same_attempt:
                self.assertEqual(row["prediction"]["retrieval_id"],"lookup")
            else:
                self.assertIsNone(row["retrieval"])
                self.assertEqual(row["earlier_retrieval_ids"],["lookup","again"])
                self.assertEqual(row["earlier_retrieval"]["prediction"]["retrieval_id"],"lookup")
                self.assertEqual(report["cross_attempt"]["explicit_demand_decisions"],1)
                self.assertEqual(report["cross_attempt"]["current_targets_by_choice"],{"reject":["c0002"]})
            self.assertEqual(report["logged_direct_edges"],0)

    def test_legacy_repeats_only_expose_history(self):
        events = trace()
        events.insert(4,dict(events[3],event_id="repeat"))
        for event in events[5:7]:
            event["attempt_id"]="next"
        report = analyze(events)
        row = report["rows"][0]
        self.assertEqual(row["earlier_retrieval_ids"],["lookup","repeat"])
        self.assertNotIn("earlier_retrieval",row)
        self.assertNotIn("prediction",row)
        self.assertEqual(report["cross_attempt"]["multiple_earlier_requests"],1)
        self.assertEqual(report["cross_attempt"]["explicit_decisions"],0)

    def test_closed_scope_and_causal_order(self):
        for change in [dict(thread_id="other"),dict(thread_id=None),
                       dict(campaign_id="other"),dict(target_ids=["wrong"]),
                       dict(attempt_id=None),dict(provider="old"),dict(version="old"),
                       dict(hit_id="other"),dict(name="alias"),dict(retrieval_id="unknown")]:
            events = trace()
            events[4].update(retrieval_id="lookup",attempt_id="next")
            events[4].update(change)
            report = analyze(events)
            self.assertEqual(report["cross_attempt"]["explicit_decisions"],0,change)
            self.assertNotIn("prediction",report["rows"][0])
        events = trace()
        events[4].update(retrieval_id="lookup",attempt_id="next")
        events[3], events[4] = events[4],events[3]
        self.assertEqual(analyze(events)["cross_attempt"]["unmatched_receipts"],1)
        # A wrong explicit reference may never take credit for another
        # matching request in the current attempt.
        events = trace()
        events[4]["retrieval_id"]="missing"
        self.assertEqual(analyze(events)["rows"][0]["observed"],[])

    def test_stale_or_unverified_selection_does_not_count(self):
        events = trace()
        events[4].update(retrieval_id="lookup",attempt_id="next")
        events[5]["attempt_id"]="next"
        events.insert(5,dict(events[4],event_id="updated",choice="local"))
        self.assertEqual(analyze(events)["cross_attempt"]["current_targets_by_choice"],
                         {"local":["c0002"]})
        events[-2].update(status="partial",verified=[])
        self.assertEqual(analyze(events)["cross_attempt"]["current_targets_by_choice"],{})
        events[-2].update(verified=["c0002"])
        events.append(dict(events[-1], event_id="invalidate",removed=["c0002"],added=[]))
        self.assertEqual(analyze(events)["cross_attempt"]["current_targets_by_choice"],{})

    def test_same_tail_needs_unambiguous_namespace(self):
        first = dict(thread_id="one", target_ids=["c0002"], attempt_id="explore")
        hits = [dict(id="Base_"+ns,hit_id=ns,version="env",origin="base",backend="index",
                     name=ns+".foo_def",canonical="Local."+ns+".foo_def",kind="fact")
                for ns in ("ARM_H","Retype_H")]
        for used, count in [("foo_def",0),("Arch.foo_def",0),("ARM_H.foo_def",1)]:
            item = fixture.candidate(proof=f"by (simp add: {used})")
            events = [
                dict(first,event_type="retrieved",event_id="lookup",hits=hits),
                dict(first,event_type="native_started",event_id="start",attempt_id="final",
                     operation="check",native_run_id="run"),
                dict(event_type="native_finished",event_id="finish",status="passed",native_run_id="run"),
                dict(event_type="selection_committed",event_id="accepted",added=["c0002"],replaced=[],
                     versions={"c0002":_digest(item)},removed=[],native_run_id="run")]
            report = analyze(events,selected={"c0002":item})["named_references"]
            self.assertEqual(report["bindings"],count,used)
            if count:
                self.assertEqual(report["details"][0]["provider"],"Base_ARM_H")

    def test_verified_name_exposure_merges_binding_aliases_without_assigning_origin(self):
        first = dict(thread_id="one", target_ids=["c0002"], attempt_id="explore")
        hit = dict(id="Base_42",hit_id="h1",version="env",origin="base",backend="index",
                   name="Arch.foo_def",canonical="Arch.foo_def",kind="fact")
        selection = {"c0002":fixture.candidate(proof="by (simp add: foo_def)")}
        events = [
            dict(first,event_type="retrieved",event_id="hit1",hits=[hit],demand_id="diag"),
            dict(first,event_type="retrieved",event_id="hit2",attempt_id="final",
                 hits=[dict(hit,name="foo_def",hit_id="h2")]),
            dict(first,event_type="job_submitted",event_id="submit",attempt_id="final",job_id="job"),
            dict(thread_id="worker",target_ids=["c0002"],event_type="native_started",event_id="start",
                 operation="check-batch",job_id="job",native_run_id="run"),
            dict(first,event_type="retrieved",event_id="late",hits=[hit]),
            dict(event_type="native_finished",event_id="finish",status="passed",native_run_id="run"),
            dict(event_type="selection_committed",event_id="accepted",added=["c0002"],replaced=[],
                 versions={"c0002":_digest(selection["c0002"])},removed=[],native_run_id="run")]
        report = analyze(events,selected=selection)
        self.assertEqual(report["decisions"],0)
        detail, = report["named_references"]["details"]
        self.assertEqual(detail["retrieval_ids"],["hit1","hit2"])
        self.assertEqual(detail["earlier_demand_retrieval_ids"],[])  # orphaned demand
        source, demand, ranking = trace()[:3]
        ranking.update(attempt_id="explore", event_id="rankA")
        events[0].update(demand_id="d",ranking_id="rankA",producer="find",policy="on",
                         intent="repair",query_hash="query",source_probe_id="p")
        audited = analyze([source,demand,ranking,*events],selected=selection)
        self.assertEqual(audited["named_references"]["earlier_demand_targets"],["c0002"])
        events[0]["thread_id"]="foreign"
        self.assertEqual(analyze(events,selected=selection)["named_references"]["earlier_attempt_bindings"],0)
        events[0]["thread_id"]="one"
        events[0]["hits"]=[dict(hit,version="unrelated")]
        self.assertEqual(analyze(events,selected=selection)["named_references"]["bindings"],0)
        with self.assertRaisesRegex(ValueError,"Selection"):
            analyze(events,selected={"c0002":fixture.candidate()})


class CrossAttemptCLI(unittest.TestCase):
    setUp = library.UnifiedLibrary.setUp
    pm = fixture.Workflow.pm
    commit = fixture.Workflow.commit
    batch = fixture.Workflow.batch
    events = library.UnifiedLibrary.events
    find = library.UnifiedLibrary.find

    @patch.dict(os.environ, CODEX_THREAD_ID="thread",PM_ATTEMPT="first")
    def test_real_cli_same_content_different_receipts(self):
        query = ("--fact","real.simps","--target","c0002")
        plain = self.find(*query)
        first = self.find(*query,"--receipt")
        second = self.find(*query,"--receipt")
        self.assertEqual(first["result"],plain)
        self.assertEqual(second["result"],plain)
        self.assertNotEqual(first["retrieval_id"],second["retrieval_id"])
        hit = plain["results"][0]["hits"][0]
        choice = ("decision","c0002","-","local","--retrieval",first["retrieval_id"],
                  "--hit",hit["hit_id"],"--name",hit["name"])
        with patch.dict(os.environ, PM_ATTEMPT="next"):
            self.pm(*choice)
            for env in [{"CODEX_THREAD_ID":"someone"},{"CAMPAIGN_ID":"other"}]:
                with patch.dict(os.environ,**env):
                    self.pm(*choice,fail=True)
            self.pm(*choice,"--version","wrong",fail=True)
            self.pm(choice[0],"c0003",*choice[2:],fail=True)
            self.pm(*choice[:6],fail=True)
        report = analyze(self.events())
        row, = report["rows"]
        self.assertEqual(row["receipt_link"],"cross_attempt")
        self.assertEqual(row["earlier_retrieval"]["version"],hit["version"])
        self.assertEqual(row["earlier_retrieval"]["prediction"]["retrieval_id"],first["retrieval_id"])
        self.assertEqual(report["unmatched_hit_references"],0)

    @patch.dict(os.environ,CODEX_THREAD_ID="thread",PM_ATTEMPT="first")
    def test_empty_request_has_no_hit(self):
        receipt = self.find("no_such_item","--origin","base","--target","c0001","--receipt")
        self.assertEqual(receipt["result"],[])
        self.assertEqual(receipt["retrieval_id"],self.events()[-1]["event_id"])
        self.pm("decision","c0001","-","local","--retrieval",receipt["retrieval_id"],
                "--hit","a"*64,"--name","unknown",fail=True)

    @patch.dict(os.environ,CODEX_THREAD_ID="thread",PM_ATTEMPT="explore")
    def test_provider_version_and_final_text(self):
        self.commit({"c0001":dict(fixture.candidate(),aux='lemma shared: "True" by simp')})
        receipt = self.find("shared","--target","c0002","--receipt")
        hit = next(h for h in receipt["result"] if h["name"]=="shared")
        choice = ("decision","c0002","c0001","import","--hit",hit["hit_id"],
                  "--name","shared","--retrieval",receipt["retrieval_id"])
        with patch.dict(os.environ,PM_ATTEMPT="final"):
            self.pm(*choice)
            self.commit({"c0002":fixture.candidate("c0001",proof="by (rule shared)")})
        selected = json.loads((self.home/"selected.json").read_bytes())
        report = analyze(self.events(),selected=selected)
        self.assertEqual(report["cross_attempt"]["current_targets_by_choice"],{"import":["c0002"]})
        self.assertEqual(report["cross_attempt"]["current_verified_direct_imports"],1)
        self.assertEqual(report["named_references"]["earlier_attempt_bindings"],1)
        self.assertTrue(report["rows"][0]["outcomes"][0]["version_match"])
        self.pm("accept",self.batch({"c0001":fixture.candidate(proof="by auto")}),"--replace")
        self.pm(*choice,fail=True)
        self.pm(*choice,"--version",hit["version"],fail=True)
        self.assertEqual(analyze(self.events())["cross_attempt"]["current_targets_by_choice"],{})
