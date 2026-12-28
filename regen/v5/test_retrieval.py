"""Regression tests run through the staged pm CLI in an isolated synthetic inventory."""
import json
import unittest
from . import test_workflow as fixture
from .test_workflow import candidate


class Retrieval(unittest.TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm
    commit = fixture.Workflow.commit
    batch = fixture.Workflow.batch

    def find(self, *args):
        return json.loads(self.pm("find", *args))

    def test_explicit_outranks_target_and_preserves_legacy_score(self):
        # Overlap with the contract name receives the legacy 3x name bonus.
        item = candidate()
        item["aux"] = 'lemma local_aux: "needle" by simp'
        self.commit({"c0001":item})
        hits = self.find("needle", "--target", "c0002")
        self.assertEqual(hits[0]["name"],"local_aux")
        self.assertGreater(hits[1]["score"],hits[0]["score"])
        self.assertEqual(hits[1]["query_score"],0)
        self.assertEqual(self.find("--target","c0002")[0]["name"],"demo_1")
        self.assertTrue(all(x["id"]!="c0002" for x in hits))
        self.assertEqual(len(self.find("needle","--target","c0002","--limit","1")),1)

    def test_library_is_ranked_alongside_providers(self):
        lib = dict(aux='lemma lib_fact: "needle" by simp',imports=[],arch=False)
        self.commit({"c0001":dict(candidate(),libraries=[lib])})
        hits = self.find("needle","--target","c0002")
        self.assertTrue(hits[0]["id"].startswith("Library_"))
        self.assertEqual(hits[0]["name"],"lib_fact")
        self.assertTrue(any(x["state"]=="planned" for x in hits))
        self.assertNotIn("examples",hits[0])

    def local(self, text, *args):
        path = self.work/"claim.thy"
        path.write_text(text)
        return self.find("--statement",path,*args)

    def test_local_query_ignores_names_proofs_and_comments(self):
        item = candidate()
        item["aux"] = ('(* lemma ignored: "x = x" *)\n'
                       'lemma first: "x = x" by simp\n'
                       'lemma second: "x = y" using first by simp')
        self.commit({"c0001":item})
        hits = self.local('lemma fresh: "x = x" (* (* nested *) *) by different',
                          "--target","c0002","--dep","c0001")
        self.assertEqual(hits[0]["name"],"first")
        self.assertEqual(hits[0]["statement_match"],"same_tokens")
        self.assertEqual(hits[0]["scope"],"direct")
        self.assertEqual(hits[0]["via"],["c0001"])
        self.assertTrue(hits[0]["same_outer_context"])
        self.assertNotIn("by simp",hits[0]["preview"])
        self.assertFalse(any(h["name"]=="ignored" for h in hits))
        self.assertTrue(all(h["statement_match"]!="same_tokens" for h in hits[1:]))
        self.assertEqual(self.local('"x = x"')[0]["scope"],"unspecified")

    def test_cartouche_and_quoted_keywords(self):
        item = candidate()
        item["aux"] = ('lemma typed: ‹(x::nat) = x› by simp\n'
                       'lemma quoted: "proof = by" by simp')
        self.commit({"c0001":item})
        for name,term in (("typed","‹(x::nat) = x›"), ("quoted",'"proof = by"')):
            h = self.local(term)[0]
            self.assertEqual((h["name"],h["statement_match"]),(name,"same_tokens"))
        self.assertNotEqual(self.local('‹(x::int) = x›')[0]["statement_match"],"same_tokens")

    def test_graph_metadata_and_cycles(self):
        lib = dict(aux='lemma in_library: "x = x" by simp',imports=["c0001"],arch=True)
        self.commit({"c0001":candidate(),"c0002":dict(candidate("c0001"),libraries=[lib]),
                     "c0003":candidate("c0002")})
        args = ("--target","c0004")
        hit = self.local('"x = x"',*args,"--dep","c0003")[0]
        key = hit["id"]
        self.assertTrue(key.startswith("Library_"))
        self.assertEqual(hit["via"],["c0003","c0002",key])
        self.assertEqual(hit["scope"],"transitive")
        self.assertFalse(hit["same_outer_context"])
        direct = self.local('"x = x"',*args,"--dep","c0001","--library",key)
        self.assertEqual(direct[0]["scope"],"direct")
        unknown = self.local('"x = x"',*args)[0]
        self.assertEqual(unknown["required_deps"],["c0001"])
        self.assertEqual(self.local('"x = x"',"--target","c0001")[0]["scope"],"cycle")
        self.pm("find","demo","--dep","c0003","--target","c0001",fail=True)
        self.pm("find","demo","--dep","c0004",fail=True)
        self.pm("find","demo","--library",key,fail=True)

    def test_staged_usage_and_metadata(self):
        self.commit({"c0001":dict(candidate(),aux='lemma our_law: "True" by simp'),
                     "c0002":candidate("c0001",proof="by (rule our_law)")})
        hits = self.find("our_law","--examples","2","--target","c0003")
        ex = hits[0]["examples"][0]
        self.assertEqual(ex["consumer"],"c0002")
        self.assertEqual(ex["relation"],"direct")
        self.assertIn("rule our_law",ex["context"])
        self.assertEqual(ex["evidence"],"selected_syntax")
        event = json.loads((self.work/"state/timeline.jsonl").read_text().splitlines()[-1])
        self.assertNotIn("rule our_law",json.dumps(event))
        self.assertEqual(event["hits"][0]["examples"][0]["version"],ex["version"])
        self.pm("find","demo","--examples","4",fail=True)
        self.assertEqual([{k:v for k,v in x.items() if k!="examples"} for x in hits],
                         self.find("our_law","--target","c0003"))

    def test_ambiguous_statement_rejected_and_drafts_are_not_selected(self):
        self.pm("plan","main")
        path = self.work/"draft"
        path.write_text('lemma draft_name: "A x" by simp')
        self.pm("share","main","c0001",path)
        hit = self.local('"A x"',"--target","c0003","--examples")[0]
        self.assertEqual(hit["scope"],"unverified")
        self.assertNotIn("examples",hit)
        path.write_text('lemma one: "A x"\nlemma two: "A x"')
        self.pm("find","--statement",path,fail=True)
        path.write_text('(* empty *)')
        self.pm("find","--statement",path,fail=True)
