import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from .tooling.vero.isabelle.telemetry import EventLog, normalize_usage
from .tooling.vero.isabelle.response_usage import ResponseUsageCollector
from .tooling.vero.isabelle.usage_audit import agent_labels, breakdown, offline, summarize


def usage(n=10, cached=8):
    return normalize_usage(dict(input_tokens=n, cached_input_tokens=cached, output_tokens=4,
                                reasoning_output_tokens=2, cache_write_input_tokens=0))


class TestAccounting(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.log = EventLog(self.path/"metrics", {"schema_version":1,"run_id":"r"})
        self.cli = self.path/"cli"
        self.cli.write_text('{"type":"thread.started","thread_id":"t"}\n{"type":"turn.started"}\n')
        (self.path/"sessions").mkdir()
        self.session = self.path/"sessions/t.jsonl"
        self.session.write_text('{"type":"session_meta","payload":{"id":"t"}}\n')

    def emit(self, kind, t, i="1", **fields):
        self.log.emit(kind, timestamp=t, invocation_id=i, **fields)

    def collector(self, i):
        self.emit("invocation_started",int(i)*10,i)
        return ResponseUsageCollector(self.log,codex_home=self.path,cli_events=self.cli,
            invocation_id=i,model="m",reasoning_effort="medium",exclusive_home=True)

    def put(self, i, u):
        record=dict(type="token_usage_record",timestamp=int(i)*10+1,
                    payload=dict(thread_id="t",response_id="r"+i,usage=u))
        with self.session.open("a") as f:
            print(json.dumps(record),file=f)

    def test_unknown_cache_never_becomes_free_or_uncached(self):
        s=summarize([dict(timestamp=1,usage=usage()),dict(timestamp=2,usage=usage(cached=None))])
        self.assertEqual(s["known_usage"]["total_tokens"],28)
        self.assertEqual(s["known_usage"]["uncached_input_tokens"],2)
        self.assertEqual(s["missing_fields"]["cached_input_tokens"],1)
        self.assertFalse(s["cache_split_complete"])
        self.assertEqual(summarize([dict(timestamp=1,usage=usage(cached=15))])["invalid_subsets"],1)

    def test_stop_resume_and_open_tail(self):
        first=self.collector("1")
        self.put("1",usage())
        first.poll()
        self.emit("invocation_stop_requested",12,cause="pause")
        summary=first.finish("interrupted")
        self.emit("invocation_finished",13,status="interrupted",accounting=summary,returncode=137)
        self.emit("invocation_stopped",14,cause="signal")
        second=self.collector("2")
        self.put("2",usage(9))
        second.poll()
        second.poll()
        live=second.live_usage()
        self.assertEqual(live["known_usage"]["total_tokens"],27)
        self.assertEqual(live["latest_input"]["t"]["input_tokens"],9)
        self.assertFalse(live["usage_complete"])
        self.assertTrue(live["prior_issues"])
        a=breakdown(self.log.events(),session_diff={},projection_ok=True)
        self.assertEqual(a["invocations"]["1"]["stop_cause"],"pause")
        self.assertIn("end_unobserved",a["invocations"]["2"]["issues"])
        self.assertIsNone(a["invocations"]["2"]["elapsed_seconds"])
        self.emit("invocation_finished",23,"2",status="completed",returncode=0)
        a=breakdown(self.log.events(),session_diff={},projection_ok=True)
        self.assertFalse(a["usage_complete"])
        self.assertEqual(a["invocations"]["2"]["issues"],[])

    def test_corrupt_tail_keeps_prior_receipt(self):
        c=self.collector("1")
        self.put("1",usage())
        self.put("2",{"input_tokens":-5})
        with self.cli.open("a") as f:
            f.write('{"type":"turn.completed","usage":{"input_tokens":5000}}\n{"partial"')
        s=c.finish("completed")
        self.assertFalse(s["usage_complete"])
        self.assertEqual(s["usage"]["total_tokens"],14)
        self.assertEqual({v["reason"] for v in self.log.events() if v["kind"]=="usage_missing"},
                         {"incomplete_final_line","invalid_response_metadata"})

    def test_readonly_archive_and_projection(self):
        c=self.collector("1")
        self.put("1",usage())
        self.put("1",usage())
        c.poll()
        self.emit("invocation_finished",12,status="completed",returncode=0)
        snapshot=self.path/"snapshot.tar"
        with tarfile.open(snapshot,"w") as tf:
            tf.add(self.session,"sessions/t.jsonl")
        result=offline(self.path,snapshot)
        self.assertTrue(result["usage_complete"])
        self.assertEqual(result["responses"],1)
        self.assertEqual(result["known_usage"]["total_tokens"],14)
        self.assertFalse(offline(self.path)["usage_complete"])
        with (self.log.directory/"events.jsonl").open("a") as f:
            f.write("{")
        self.assertIn("projection_mismatch",offline(self.path,snapshot)["issues"])

    def test_observed_names_do_not_merge(self):
        events=[dict(campaign_id="r",thread_id="a",agent_id=v) for v in ["peer1","main"]]
        self.assertEqual(agent_labels(events,"r"),{"a":["main","peer1"]})
        self.assertEqual(agent_labels(events,"other"),{})

    def test_window_and_duplicate_guard(self):
        c=self.collector("1")
        self.put("1",usage())
        c.poll()
        self.emit("invocation_finished",10.5,status="completed")
        rows=self.log.events()
        self.assertIn("outside_invocation_window",breakdown(rows,projection_ok=True,session_diff={})["issues"])
        with self.assertRaises(ValueError):
            breakdown(rows+rows)
