import json
import os
import unittest
from unittest.mock import patch

from . import test_workflow as fixture
from .collaboration import collaboration, messages
from .test_workflow import candidate


class Collaboration(unittest.TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm
    commit = fixture.Workflow.commit
    batch = fixture.Workflow.batch

    def events(self):
        return list(map(json.loads, (self.work/"state/timeline.jsonl").read_text().splitlines()))

    def test_receipts_and_content(self):
        self.pm("plan","main","helper")
        self.pm("tasks","main")
        self.pm("brief","main")
        self.pm("note","main","work item")
        with patch.dict(os.environ, CODEX_THREAD_ID="m", PM_ATTEMPT="a"):
            self.pm("brief","main")
            self.pm("decision","c0001","-","local","--source","board_exchange","--ref","2","--name","other")
        self.pm("events")
        frag = self.work/"helper.aux"
        frag.write_text('lemma private_helper: "True" by simp')
        batch = self.work/"input.json"
        item = dict(candidate(),aux=frag.read_text())
        batch.write_text(json.dumps({"c0001":item}))
        with patch.dict(os.environ, PM_AGENT="helper", CODEX_THREAD_ID="h"):
            ref = self.pm("exchange","send","c0001","main")
            self.pm("artifact","offer","c0001",frag)
            self.pm("artifact","offer","c0001",batch,"--candidate")
        with patch.dict(os.environ, PM_AGENT="main", CODEX_THREAD_ID="m", PM_ATTEMPT="a"):
            self.pm("exchange","receive","c0002","helper","--ref",ref)
            self.pm("exchange","receive","c0001","helper","--ref",ref)
            self.pm("artifact","read","c0001",frag,"--batch",batch)
            self.pm("artifact","read","c0001",batch,"--candidate")
            self.pm("artifact","read","c0001",self.source,fail=True)
            self.pm("artifact","read","c0001",frag,"--batch",batch,"--candidate",fail=True)
            self.pm("decision","c0001","-","template","--source","board_exchange",
                    "--source","shared_file","--source","direct_message","--ref",ref)
            self.commit({"c0001":item})
        events = self.events()
        report = collaboration(events + events, {"c0001":item})
        self.assertEqual(report["events"]["board_view"], 4)
        self.assertEqual(report["totals"]["paired_message_receipts"], 1)
        self.assertEqual(report["totals"]["file_reads_matching_final"], 2)
        self.assertEqual(report["totals"]["cross_agent_file_targets"], 1)
        self.assertIn("referenced_board_view", report["details"]["decisions"][0]["observed"])
        self.assertIn("paired_message_receipt", report["details"]["decisions"][1]["observed"])
        self.assertNotIn(ref, str(events))
        self.assertNotIn(frag.read_text(), str(events))
        with self.assertRaises(ValueError):
            collaboration(events, {"c0001":candidate()})
        self.pm("accept", self.batch({"c0001":candidate(proof="by auto")}), "--replace")
        after = collaboration(self.events(), {"c0001":candidate(proof="by auto")})
        self.assertEqual(after["totals"]["cross_agent_file_targets"], 0)

    def test_native_envelopes(self):
        msg = dict(type="agent_message", id="r",author="/root",recipient="/root/b",
                   content=[dict(text="Message Type: MESSAGE\n"),dict(encrypted_content="secret")])
        call = dict(type="function_call",name="send_message",call_id="id",
                    arguments=json.dumps(dict(target="b",message="secret")))
        for directory, role in [("sessions","exec"),("archived_sessions",
                              {"subagent":{"thread_spawn":{"agent_path":"/root/b"}}})]:
            path = self.base/directory/"rollout-x.jsonl"
            path.parent.mkdir()
            with path.open("w") as h:
                print(json.dumps(dict(payload=dict(source=role))),file=h)
                for item in (call,msg,msg):
                    print(json.dumps(dict(type="response_item",payload=item)),file=h)
        m = messages(self.base)
        self.assertEqual((m["send_calls"],m["inbox_records"]),(1,1))
        self.assertEqual(len(m["routes"]), 1)
        self.assertNotIn("secret", str(m))

