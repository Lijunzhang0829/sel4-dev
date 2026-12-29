"""Exercise the staged CLI, its trace, and optional real in-container backend."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from .knowledge import analyze
    from . import test_workflow as fixture
    from .work import foundation, prepare_facts


class UnifiedLibrary(unittest.TestCase):
    def setUp(self):
        fixture.Workflow.setUp(self)
        self.root = self.work / "state/foundation"
        self.env = "1"*64

        def sample(file):
            file.write_text(
                "fact\tParent.real.simps\treal.simps Parent.real.simps\tpermanent tokenpair\n"
                "fact\tParent.x_def\tParent.x_def\tP x\n"
                "fact\tParent.long\tlong\t" + "large "*110 + "\n"
                "constant\tParent.real\treal\tbool\n"
                "abbreviation\tParent.is_x\tis_x\tbool = x\nPM_EXPORT_DONE\n")
        prepare_facts.prepare(self.root, self.env, sample)

    def pm(self, *args, **kw):
        return fixture.Workflow.pm(self, *args, **kw)

    def batch(self, data):
        return fixture.Workflow.batch(self, data)

    def find(self, *args):
        return json.loads(self.pm("find", *args))

    def events(self):
        return [json.loads(x) for x in (self.work/"state/timeline.jsonl").read_text().splitlines()]

    def test_shared_miss_only_for_confirmed_immutable_context(self):
        from concurrent.futures import ThreadPoolExecutor
        probe = self.work/'probe'
        probe.write_text("""#!/usr/bin/env python3
import sys,uuid
from pathlib import Path
q = sys.stdin.read()
name = q.splitlines()[1]
run = uuid.uuid4().hex
folder = Path('state/probe')/run
folder.mkdir()
(folder/'input').write_text(run+'S1'+q)
print(run,'error 0.1')
print('PROBE_ERROR Undefined fact: "' + name + '"')
if name != 'incomplete':
    print('PROBE_DONE',run)
sys.exit(1)
""")
        def ask(target, name='missing', *flags):
            return self.find('--target',target,'--fact',name,*flags)['results'][0]
        with patch.dict(os.environ,PM_NEGATIVE_FACT_CACHE='1'):
            with ThreadPoolExecutor(2) as pool:
                replies = list(pool.map(ask, ['c0001','c0002']))
            self.assertEqual(sorted(r['negative_cache'] for r in replies),['hit','stored'])
            hit = next(r for r in replies if r['negative_cache']=='hit')
            self.assertNotIn('probe_id',hit)
            self.assertEqual(hit['source_probe_id'],next(r['probe_id'] for r in replies if 'probe_id' in r))
            self.assertEqual(self.events()[-1]['observations'][0]['negative_cache'] in ('hit','stored'),True)
            self.assertEqual(ask('c0002')['backend'],'negative_cache')
            with patch.dict(os.environ,PM_NEGATIVE_FACT_CACHE='0'):
                self.assertEqual(ask('c0002')['backend'],'isabelle')
            with patch.dict(os.environ,L4V_ARCH='another'):
                self.assertEqual(ask('c0002')['negative_cache'],'stored')
            self.assertNotIn('negative_cache',ask('c0002','incomplete'))
            self.assertNotIn('negative_cache',ask('c0002','incomplete'))
            prefix = self.base/'pre'
            prefix.write_text('lemma helper: "True" by simp')
            self.assertEqual(ask('c0002','missing','--prefix',str(prefix))['backend'],'isabelle')
            fixture.Workflow.commit(self, {'c0001':dict(fixture.candidate(),
                                    aux='lemma missing: "True" by simp')})
            self.assertEqual(ask('c0002')['status'],'requires_import')

    def test_lanes_and_scoped_hints(self):
        fixture.Workflow.commit(self, {"c0001":dict(fixture.candidate(),
                                aux='lemma shared: "tokenpair" by simp')})
        hits = self.find("tokenpair", "--limit", "2")
        self.assertEqual([h["origin"] for h in hits], ["generated","base"])
        self.assertEqual(self.find("permanent","--origin","base")[0]["kind"], "fact")
        self.assertTrue(all(h["origin"]=="generated" for h in self.find("tokenpair","--origin","generated")))
        self.assertEqual(self.find("real.simps","--limit","1")[0]["canonical"],"Parent.real.simps")
        results = self.find("--fact","is_x_def","--fact","real_def","--fact","x_def",
                            "--fact","real.simps","--fact","shared","--target","c0002")["results"]
        self.assertEqual(results[0]["symbol_kind"], "abbreviation")
        self.assertIn("real.simps", results[1]["alternatives"])
        self.assertEqual(results[2]["alternatives"], ["Parent.x_def"])
        self.assertEqual(results[3]["hits"][0]["scope"], "arch")
        self.assertEqual(results[4]["status"], "requires_import")
        self.assertEqual(results[4]["providers"][0]["id"], "c0001")
        batch = self.find("--fact","invalid name","--fact","real.simps")
        self.assertEqual([r["status"] for r in batch["results"]],["invalid","indexed"])
        self.assertFalse(any(x["event_type"]=="probe_queued" for x in self.events()))

    def test_full_fact_and_no_body_in_trace(self):
        short = self.find("--fact","long")["results"][0]["hits"][0]
        full = self.find("--fact","long","--full")["results"][0]["hits"][0]
        self.assertTrue(short["truncated"])
        self.assertFalse(full["truncated"])
        self.assertEqual(full["preview"], "large "*110)
        self.assertNotIn("large large",str(self.events()))
        self.assertEqual(short["hit_id"],full["hit_id"])

    def test_default_protects_existing_generated_window(self):
        items = "\n".join(f'lemma shared_{n}: "tokenpair" by simp' for n in range(9))
        fixture.Workflow.commit(self, {"c0001":dict(fixture.candidate(),aux=items)})
        merged = self.find("tokenpair")
        prior = self.find("tokenpair","--origin","generated")
        self.assertEqual(len(prior), 6)
        self.assertEqual(merged[:6], prior)
        self.assertEqual([h["name"] for h in merged[6:]], ["Parent.real.simps"])
        self.assertEqual(len(self.find("tokenpair","--limit","3")), 3)

    def test_decision_references_same_attempt_and_target_only(self):
        with patch.dict(os.environ, CODEX_THREAD_ID="one", PM_ATTEMPT="attempt"):
            hit = self.find("--fact","real.simps","--target","c0001")["results"][0]["hits"][0]
            for t in ("c0001","c0002"):
                self.pm("decision",t,"-","local","--name","real.simps","--hit",hit["hit_id"])
            with patch.dict(os.environ, PM_ATTEMPT="other"):
                self.pm("decision","c0001","-","local","--name","real.simps","--hit",hit["hit_id"])
        report = analyze(self.events())
        self.assertEqual(report["decisions_by_matched_origin_backend"], {"base/index":1})
        self.assertEqual(report["unmatched_hit_references"], 2)
        self.assertEqual(report["rows"][0]["retrieval"]["canonical"], "Parent.real.simps")

    def test_no_index_on_rejected_exports(self):
        target = self.base / "incomplete"
        self.source.write_text("fact\tA\ta\tX\n")
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            foundation.build(self.source, target, self.env)
        self.assertFalse(target.exists())
        with self.assertRaisesRegex(ValueError, "Incompatible"):
            foundation.connect(self.root / "base.sqlite", "2"*64)

    def test_no_silent_context_drop(self):
        self.pm("find","--local",fail=True)
        self.pm("find","--pattern","foo","--term","test",fail=True)
        self.pm("find","--fact","real.simps","--dep","c0002",fail=True)
        self.pm("find","--statement","-","--local",fail=True)
        self.pm("find","--fact","real.simps","--library","Library_wrong",fail=True)
        self.pm("find","--term","foo","--origin","base",fail=True)

    def test_proof_observations_need_explicit_hits(self):
        actor = dict(thread_id="a",attempt_id="t",target_ids=["c0001"])
        hit = dict(id="live_1", hit_id="a"*64, backend="isabelle", origin="local",
                   version="v", name="H", probe_id="p", scope_hash="s")
        evidence = dict(**actor, event_type="retrieved", event_id="query", hits=[hit])
        d = dict(**actor, event_type="helper_decision", event_id="d", hit_id="a"*64,
                 name="H", choice="local", reason="available", provider="-")
        matched = analyze([evidence,d])["rows"][0]["retrieval"]
        self.assertEqual((matched["scope_hash"],matched["probe_id"]),("s","p"))
        for change in (dict(name="Z"),dict(thread_id="b"),dict(provider="c0002"),dict(version="u")):
            self.assertEqual(analyze([evidence,{**d,**change}])["unmatched_hit_references"],1)
        self.assertEqual(analyze([d,evidence])["unmatched_hit_references"],1)
        second = dict(hit, hit_id="b"*64, scope_hash="branch2")
        events = [evidence, d, dict(evidence, event_id="query2", hits=[second]),
                  dict(d, event_id="d2", hit_id=second["hit_id"]),
                  dict(d, event_id="d3", hit_id=second["hit_id"]),
                  dict(**actor, event_type="native_started", event_id="start",
                       native_run_id="r", operation="check"),
                  dict(event_type="native_finished", event_id="end", native_run_id="r", status="passed"),
                  dict(event_type="selection_committed",event_id="accept",native_run_id="r",
                       added=["c0001"], removed=[], replaced=[], direct_dependencies={"c0001":{}})]
        report = analyze(events)
        self.assertEqual([r["superseded"] for r in report["rows"]],[False,True,False])
        self.assertEqual(report["current_targets_by_matched_origin_backend_choice"],
                         {"local/isabelle/local":["c0001"]})


def native_cases():
    """Run with /work, /task and the real Probe server as in step-cache-smoke."""
    def find(*args):
        raw = subprocess.check_output(["./pm","find","--target","c0001", *args], text=True)
        return json.loads(raw)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "open"
        path.write_text('lemma live: fixes a :: nat assumes h1: "a = 2" shows "a = 2"\nproof -\n')
        scope = find("--local","--context",path)
        assert scope.get("goals") == ["a = 2"] and not scope["publishable"], scope
        h1 = next(x for x in scope["hits"] if x["name"] == "h1")
        assert h1["origin"] == "local" and h1["hit_id"]
        both = find("--context",path,"--fact","no_such_fact_pm","--fact","h1")["results"]
        assert both[0]["status"] == "error" and both[1]["hits"][0]["preview"] == "a = 2", both
        assert find("--fact","h1")["results"][0]["status"] == "error"
        assert "nat" in find("--context",path,"--term","a")["hits"][0]["preview"]
        found = find("--pattern","no_fail _ (machine_op_lift _)")
        assert any(h["name"].endswith("no_fail_machine_op_lift") for h in found["hits"]), found
        print("Unified CLI: scoped facts, batch isolation, bindings, type and pattern checks passed")


if __name__ == "__main__" and sys.argv[1:] == ["--native"]:
    native_cases()
