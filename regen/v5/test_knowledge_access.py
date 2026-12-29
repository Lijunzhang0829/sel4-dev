"""End-to-end, staged CLI checks for knowledge access. External Isabelle is stubbed."""
import json
import os
import unittest
from unittest.mock import patch

from . import test_analysis, test_workflow
from .knowledge import analyze


class AccessCLI(unittest.TestCase):
    setUp = test_workflow.Workflow.setUp
    pm = test_workflow.Workflow.pm
    commit = test_workflow.Workflow.commit
    batch = test_workflow.Workflow.batch
    events = test_analysis.Staged.events
    report = test_analysis.Staged.report

    def publish(self, text='lemma reusable: "tagword" by simp'):
        with patch.dict(os.environ, PM_AGENT="peer", CODEX_THREAD_ID="p"):
            self.commit({"c0001":dict(test_workflow.candidate(), aux=text)})

    def consume(self, name="reusable"):
        self.commit({"c0003":test_workflow.candidate("c0001", proof="by (rule "+name+")")})

    def search(self, *query):
        result = json.loads(self.pm("find", *query, "--origin", "generated",
                                    "--receipt", "--target", "c0002"))
        hit = next(h for h in result["result"] if h["name"]=="reusable")
        return ("decision","c0003","c0001","import","--name","reusable","--hit",hit["hit_id"],
                "--retrieval",result["retrieval_id"])

    @patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="search")
    def test_explicit_cross_target_and_history(self):
        self.publish()
        choice = self.search("tagword")
        self.search("tagword")
        self.search("reusable tagword")
        with patch.dict(os.environ, PM_ATTEMPT="next"):
            self.pm(*choice, fail=True)
            for env in [dict(PM_AGENT="other"),dict(CODEX_THREAD_ID="other"),dict(CAMPAIGN_ID="other")]:
                with patch.dict(os.environ, **env):
                    self.pm(*choice, "--from-target","c0002", fail=True)
            self.pm(*choice,"--from-target","c0004",fail=True)
            self.pm(*choice,"--from-target","c0002")
            self.consume()
        report = self.report(self.events())
        path, = report["knowledge_paths"]
        self.assertEqual([e["classification"] for e in path["exposures"]],
                         ["first_observed_search","previously_seen","known_name"])
        self.assertTrue(all(e["scope"]=="cross_target" for e in path["exposures"]))
        decision, = report["decisions"]
        self.assertEqual(path["explicit_cross_target"], [decision["event"]])
        self.assertEqual(decision["receipt_link"], "cross_target")
        self.assertEqual(decision["cross_target_retrieval"]["attempt_id"], "search")
        self.assertEqual(report["summary"]["groups"]["all"]["named_helper_after_library"], 0)
        self.assertEqual(report["summary"]["knowledge_access"]["helper_targets"]["cross_target"], 1)
        self.assertEqual(analyze(self.events())["unmatched_hit_references"],0)
        # No fallback to a different matching hit if the stated receipt was changed.
        events = self.events()
        receipt = next(e for e in events if e["event_id"]==choice[-1])
        receipt["agent_id"] = "other"
        self.assertFalse(analyze(events)["cross_target_receipts"])
        self.pm("accept",self.batch({"c0001":test_workflow.candidate(proof="by auto")}),"--replace")
        self.pm(*choice,"--from-target","c0002",fail=True)
        self.pm(*choice,"--from-target","c0002","--version",receipt["hits"][0]["version"],fail=True)

    @patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="a")
    def test_explicit_name_and_implicit_show_history(self):
        self.publish()
        self.pm("show","c0001")
        self.search("tagword")
        self.pm("find","--fact","reusable","--target","c0003")
        self.consume()
        r = self.report(self.events())
        path, = r["knowledge_paths"]
        exposure = path["exposures"]
        self.assertEqual([e["route"] for e in exposure], ["show","find","find"])
        self.assertEqual(exposure[0]["scope"], "unbound")
        self.assertEqual(exposure[1]["classification"], "previously_seen")
        self.assertEqual(exposure[2]["classification"], "known_name")
        self.assertEqual(r["summary"]["groups"]["all"]["named_helper_after_library"], 1)
        self.assertNotIn("tagword",json.dumps(r["accesses"]))

    @patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="a")
    def test_handoff_is_a_hint_not_full_provider(self):
        self.pm("plan","main")
        self.pm("need","main","c0003","c0001","dependency")
        self.publish()
        self.pm("handoff","main","--target","c0003")
        self.consume()
        r = self.report(self.events())
        row, = [a for a in r["accesses"] if a["route"]=="handoff"]
        self.assertIn("c0001",[x["provider"] for x in row["items"]])
        self.assertEqual(r["knowledge_paths"][0]["exposures"], [])

    @patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="a")
    def test_prepublication_across_goal_labels_and_file_loss(self):
        text = 'lemma reusable: "tagword" by simp'
        file = self.work/"peer-draft"
        file.write_text(text)
        self.pm("plan","peer")
        with patch.dict(os.environ, PM_AGENT="peer",CODEX_THREAD_ID="p"):
            self.pm("share","peer","c0001",file)
            self.pm("artifact","offer","c0001",file)
        share, = [e for e in self.events() if e["event_type"]=="board_share"]
        self.pm("draft","c0001",share["version"],"--target","c0002")
        self.pm("artifact","read","c0003",file)
        self.assertNotIn("tagword",str(self.events()))
        self.assertNotIn("reusable",str(self.events()))
        file.unlink()
        self.publish(text)
        self.consume()
        r = self.report(self.events())
        path, = r["knowledge_paths"]
        self.assertEqual([v["route"] for v in path["exposures"]],["draft","artifact_read"])
        self.assertTrue(all(v["before_publication"] for v in path["exposures"]))
        self.assertEqual(r["summary"]["knowledge_access"]["helper_targets"]["before_publication"],1)
        self.assertEqual(r["summary"]["groups"]["all"]["joint_text"],0)
        events = self.events()
        for e in events:
            if e["event_type"] in ("draft_read","proof_file") and e.get("access"):
                e["access"]["declarations"][0]["block"] = "stale"
        self.assertEqual(self.report(events)["knowledge_paths"][0]["exposures"],[])

    @patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="a")
    def test_alias_and_past_miss(self):
        self.pm("find","reusable","--target","c0002")
        self.publish("lemmas reusable = tagword")
        self.search("tagword")
        self.consume()
        r = self.report(self.events())
        path, = r["knowledge_paths"]
        self.assertEqual(path["name"],"reusable")
        self.assertEqual(path["exposures"][0]["classification"], "previously_seen")

    @patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="a")
    def test_draft_cannot_authorize_a_cross_target_import(self):
        text = 'lemma reusable: "tagword" by simp'
        self.pm("plan","main")
        f = self.work/"draft"
        f.write_text(text)
        self.pm("share","main","c0001",f)
        args = self.search("tagword")
        self.pm(*args,"--from-target","c0002",fail=True)
        self.publish(text)
        self.pm(*args,"--from-target","c0002",fail=True)

    @patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="a")
    def test_library_access_no_search_credit(self):
        lib = dict(aux='lemma reusable: "True" by simp',imports=[],arch=False)
        with patch.dict(os.environ, PM_AGENT="peer", CODEX_THREAD_ID="p"):
            self.commit({"c0001":dict(test_workflow.candidate(),libraries=[lib])})
        from .work.native import library_name
        p = library_name(lib)
        self.pm("get-library",p,"--target","c0002")
        self.commit({"c0003":dict(test_workflow.candidate(proof="by (rule reusable)"),libraries=[lib])})
        report = self.report(self.events())
        path, = report["knowledge_paths"]
        obs, = path["exposures"]
        self.assertEqual((obs["route"],obs["scope"]),("get-library","cross_target"))
        self.assertFalse(report["summary"]["knowledge_access"]["find_items"])

    @patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="a")
    def test_scoped_show_only_attributes_exposed_declarations(self):
        self.publish('lemma other: "True" by simp\nlemma reusable: "True"\n  by simp')
        def show(*args, **kw):
            return self.pm("show","c0001","--target","c0003",*args,**kw)
        self.assertEqual(show("--statement"), 'lemma demo_1: "True"')
        self.assertEqual(show("--declaration","other"),'lemma other: "True" by simp')
        self.assertEqual(show("--aux-lines","2:2"),'lemma reusable: "True"')
        show("--aux-lines","0:1",fail=True)
        show("--declaration","missing",fail=True)
        self.consume()
        sh, decl, part = [e for e in self.events() if e.get("view") in ("statement","declaration","aux_lines")]
        self.assertEqual(sh["event_type"],"contract_read")
        self.assertEqual(len(decl["access"]["declarations"]),1)
        self.assertEqual(part["access"]["declarations"],[])
        self.assertFalse(self.report(self.events())["knowledge_paths"][0]["exposures"])
        self.assertIn("by simp",show("--aux-lines","2:3"))
        self.assertEqual(len(self.events()[-1]["access"]["declarations"]),1)

    @patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="a")
    def test_statement_only_show_cannot_imply_provider_read(self):
        self.pm("show","c0001","--target","c0003")
        self.publish()
        self.consume()
        r = self.report(self.events())
        planned, = [x for x in r["accesses"] if x["route"]=="show"]
        self.assertEqual(planned["items"][0]["state"],"planned")
        self.assertFalse(r["knowledge_paths"][0]["exposures"])
        self.assertEqual(r["summary"]["counts"]["provider_read"],0)

    @patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="a")
    def test_unrelated_thread_and_late_output(self):
        self.publish()
        with patch.dict(os.environ, CODEX_THREAD_ID="other"):
            self.pm("show","c0001","--target","c0003")
        self.consume()
        self.pm("show","c0001","--target","c0003")
        r = self.report(self.events())
        self.assertFalse(r["knowledge_paths"][0]["exposures"])

    @patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="a")
    def test_base_fact_cannot_cross_targets(self):
        from .work import prepare_facts
        prepare_facts.prepare(self.work/"state/foundation", "1"*64, lambda f:f.write_text(
            "fact\tParent.x_def\tParent.x_def x_def\tP x\nPM_EXPORT_DONE\n"))
        result = json.loads(self.pm("find","--fact","x_def","--target","c0002","--receipt"))
        hit = result["result"]["results"][0]["hits"][0]
        self.pm("decision","c0003","-","local","--name",hit["name"],"--hit",hit["hit_id"],
                "--retrieval",result["retrieval_id"],"--from-target","c0002",fail=True)
