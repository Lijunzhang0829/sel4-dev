"""Deterministic causal checks for the opt-in generated-helper window."""
import json
import os
from unittest import TestCase
from unittest.mock import patch

from . import test_workflow as fixture
from .work.retirement import History, Window


class Rules(TestCase):
    def setUp(self):
        self.h = History(8)
        self.key = ("p", "helper")

    def add(self, target, *providers):
        self.h.observe(dict(event_type="selection_committed", selection_seq=self.h.seq+1,
                            after="digest", added=[target], removed=[], replaced=[],
                            direct_dependencies={target:dict.fromkeys(providers, "version")}))

    def test_progress_pins_release_after_commit(self):
        self.add("p")
        self.add("q")
        self.assertFalse(Window(self.h,"K2","t").active(self.key))
        self.h.observe(dict(event_type="board_need",target_ids=["t"],provider="p"))
        self.assertTrue(Window(self.h,"K3","other").active(self.key))
        self.h.observe(dict(event_type="board_unneed",target_ids=["t"],provider="p"))
        self.assertFalse(Window(self.h,"K3","other").active(self.key))
        self.h.observe(dict(event_type="helper_decision",target_ids=["t"],provider="p",
                            name="helper",choice="import"))
        self.assertTrue(Window(self.h,"K3","other").active(self.key))
        self.assertTrue(Window(self.h,"K1","other").active(self.key))
        self.assertFalse(Window(self.h,"K3","other").active(("p","other")))
        self.add("t")
        self.assertFalse(Window(self.h,"K3","other").active(self.key))
        self.assertFalse(Window(self.h,"K1","other").active(self.key))

    def test_k4_is_scoped_and_never_promotes_its_own_results(self):
        self.add("p")
        self.add("q")
        w = Window(self.h,"K4","t")
        self.assertTrue(w.admit(self.key,4,4))
        self.assertEqual(w.stats["reactivated"],1)
        self.assertFalse(Window(self.h,"K4","t").admit(self.key,1,0))
        for _ in range(8):
            self.h.observe(dict(event_type="probe_finished",logical_target="t",probe_purpose="query",status="error"))
        self.assertFalse(Window(self.h,"K4","t").admit(self.key,1,0))
        for _ in range(8):
            self.h.observe(dict(event_type="probe_finished",logical_target="t",probe_purpose="proof",status="error"))
        self.assertTrue(Window(self.h,"K4","t").admit(self.key,1,0))
        self.assertFalse(Window(self.h,"K4","other").admit(self.key,1,0))

    def test_republication_and_partial_logs_do_not_hide_anything(self):
        self.add("p","Library_one")
        self.add("q","Library_one")
        self.assertEqual(self.h.published["Library_one"],1)
        self.h.observe(dict(event_type="selection_committed",removed=["p"],replaced=[]))
        self.assertTrue(Window(self.h,"K2","t").active(self.key))
        with self.assertRaises(ValueError):
            Window(self.h,"K5","t")


class CliTest(TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm
    commit = fixture.Workflow.commit
    batch = fixture.Workflow.batch

    def test_generated_dormancy_and_bypasses(self):
        item = dict(fixture.candidate(),aux='lemma fragile: "True" by simp',
                    libraries=[dict(arch=False,imports=[],aux='lemma rare: "True" by simp')])
        self.commit({"c0001":item})
        self.commit({"c0002":fixture.candidate()})
        journal = self.work/"state/timeline.jsonl"
        def find(policy,*args):
            with patch.dict(os.environ, PM_RETIREMENT=policy):
                result=json.loads(self.pm("find", *args,"--target","c0003"))
            return result, json.loads(journal.read_text().splitlines()[-1])
        def names(results):
            return {r["name"] for r in results}
        before,log = find("K0","fragile")
        self.assertNotIn("retirement",log)
        hidden,log = find("K2","fragile")
        self.assertNotIn("fragile",names(hidden))
        self.assertNotIn("rare",names(hidden))
        self.assertEqual(log["retirement"]["dormant"],2)
        self.assertIn("demo_1",names(hidden))
        self.assertIn("fragile",names(find("K4","fragile")[0]))
        self.assertIn("fragile",names(find("K2","fragile","--dep","c0001")[0]))
        exact, log = find("K2","--fact","rare")
        self.assertEqual(exact["results"][0]["status"],"requires_import")
        self.assertNotIn("retirement",log)
        statement = self.work/"claim"
        statement.write_text('"True"')
        self.assertIn("fragile",names(find("K2","--statement",statement)[0]))
        with journal.open("ab") as f:
            f.write(b'{"torn":1')
        restored,log = find("K2","fragile")
        self.assertEqual(before,restored)
        self.assertEqual(log["retirement"]["fallback"], "incomplete_history")

    def test_unsafe_replacement_falls_back_to_full(self):
        self.commit({"c0001":dict(fixture.candidate(),aux='lemma old: "True" by simp')})
        self.pm("accept",self.batch({"c0001":dict(fixture.candidate(),aux='lemma new_name: "True" by simp')}),"--replace")
        self.commit({"c0002":fixture.candidate()})
        with patch.dict(os.environ,PM_RETIREMENT="K2"):
            hits=json.loads(self.pm("find","new_name"))
        self.assertEqual(hits[0]["name"],"new_name")
        event=json.loads((self.work/"state/timeline.jsonl").read_text().splitlines()[-1])
        self.assertTrue(event["retirement"]["fallback"])
