import copy
import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from .work import knowledge_graph as graph
from .work.native import digest, encode, library_name


def item(*imports, aux="", proof="by simp", libraries=()):
    return dict(aux=aux, proof=proof, imports=list(imports), libraries=list(libraries))


def project(inv, selected):
    """Exercise independently opened snapshots sharing one on-disk cache."""
    index = graph.Graph(inv, selected)
    return sorted(index.docs), index.stats["snapshot_hash"]


class KnowledgeGraph(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.inv = SimpleNamespace(home=self.home, by_id={
            f"c{i:04}": dict(name=f"goal_{i}", statement=f'lemma goal_{i}: "True"')
            for i in range(1, 10)})
        self.selected = {"c0001": item(aux='lemma first: "True" by simp\nlemma second: "True" by simp')}
        self.target = "c0009"

    def hit(self, name, provider="c0001", **fields):
        version = provider[8:] if provider.startswith("Library_") else digest(encode(self.selected[provider]))
        hit = dict(id=provider, name=name, version=version, state="selected", query_score=0,
                   score=3, preview="PRIVATE statement")
        return {**hit, **fields}

    def rank(self, hits, intent="auto", limit=6, **kwargs):
        return graph.rerank(self.inv, self.selected, self.target, hits, limit, intent, **kwargs)

    def test_direct_import_family_and_citation_weights(self):
        lib = dict(aux='lemma external: "True" by simp', arch=False, imports=[])
        key = library_name(lib)
        self.selected["c0002"] = item("c0001", aux='lemma family: "True" by simp',
                                      proof="using external second second by simp", libraries=[lib])
        for k in ("c0002", self.target):
            self.inv.by_id[k]["statement"] = 'lemma demo: "KernelObject"'
        hits = [self.hit("first"), self.hit("family", "c0002"), self.hit("second"), self.hit("external", key)]
        result, report = self.rank(hits)
        self.assertEqual([h["name"] for h in result], ["external", "second", "family", "first"])
        self.assertEqual(report["graph"]["citations"], 2)
        for row, vote in zip(report["hits"], [1.15, 1.15, .35, .15]):
            self.assertEqual(row["T"], 0.)
            self.assertAlmostEqual(row["R"], .75 * vote / 1.15, places=6)
        self.assertEqual(report["hits"][0]["version"], key[8:])

    def test_scope_ambiguity_qualifiers_and_shadowing(self):
        self.selected.update(
            c0002=item(aux='lemma second: "True" by simp'),
            c0003=item("c0001", "c0002", proof="by (rule second)"),
            c0004=item("c0003", proof="by (rule Goal_c0001.second)"),
            c0005=item("c0003", proof="by (rule Other.second)"),
            c0006=item("c0001", proof='(* using first *)\ntext ‹rule first›\nby (cases "first")'),
            c0007=item("c0001", aux=r'lemma local: "True" by (all \<open>solves ‹rule second›\<close>)'),
            c0008=item("c0001", proof="using second by simp"))
        self.inv.by_id["c0008"]["statement"] = 'lemma goal_8: assumes second: "True" shows "True"'
        g = graph.Graph(self.inv, self.selected)
        self.assertEqual({t: refs for t, refs in g.cited.items() if refs},
                         {"c0004": [("c0001", "second")], "c0007": [("c0001", "second")]})

    def test_lexical_slots_are_immutable_and_promotion_precedes_cutoff(self):
        self.selected["c0002"] = item(aux='lemma wanted: "RareSignal" by simp')
        self.inv.by_id[self.target]["statement"] = 'lemma goal_9: "rare_signal"'
        hits = [self.hit("first", query_score=2), self.hit("goal_1"), self.hit("draft", state="draft"),
                self.hit("future", state="planned"), self.hit("second"), self.hit("wanted", "c0002")]
        original = copy.deepcopy((self.selected, hits))
        result, report = self.rank(hits, limit=5)
        self.assertEqual((self.selected, hits), original)
        self.assertEqual(result, [*hits[:4], hits[5], hits[4]])
        self.assertEqual([(h["query_score"], h["state"]) for h in hits],
                         [(h["query_score"], h["state"]) for h in result])
        self.assertEqual(report["changed"], 1)
        self.assertEqual(report["candidates"], 3)
        self.assertEqual([(r["old_position"], r["new_position"]) for r in report["hits"]], [(1, 1), (6, 5)])
        self.assertEqual(report["hits"][-1]["T"], 1.)
        self.assertNotIn("PRIVATE", json.dumps(report))
        self.assertEqual(self.rank(hits, query="second")[0], hits)

    def test_auto_discover_reuse_and_stale_exposure(self):
        hits = [self.hit("first"), self.hit("second")]
        exposed = {("c0001", "second", hits[1]["version"])}
        for intent in ("auto", "reuse"):
            result, report = self.rank(hits, intent, exposed=exposed)
            self.assertEqual(result, hits[::-1])
            self.assertEqual(report["hits"][0]["E"], .5)
        result, report = self.rank(hits, "discover", exposed=exposed)
        self.assertEqual(result, hits)
        self.assertTrue(all(r["E"] == 0 for r in report["hits"]))
        self.selected["c0001"]["proof"] = "by auto"
        self.assertEqual(self.rank([self.hit("first"), self.hit("second")], exposed=exposed)[1]["changed"], 0)
        self.assertEqual(self.rank(hits, exposed=exposed)[1]["candidates"], 0)

    def test_rare_features_outweigh_common_ones_and_imports_respect_scope(self):
        self.selected = dict(c0001=item(aux='lemma first: "Frequent" by simp'),
                             c0002=item(aux='lemma second: "Distinctive" by simp'),
                             c0003=item(aux='lemma third: "Frequent" by simp'))
        self.inv.by_id[self.target]["statement"] = 'lemma goal_9: "Frequent Distinctive"'
        hits = [self.hit("first"), self.hit("second", "c0002")]
        result, report = self.rank(hits)
        self.assertEqual(result, hits[::-1])
        self.assertGreater(report["hits"][0]["T"], report["hits"][1]["T"])
        result, report = self.rank(hits, signal={"scope": ["c0001"]})
        self.assertEqual(result, hits)
        self.assertEqual([h["R"] for h in report["hits"]], [.75, 0.])

    def test_an_ambiguous_helper_never_displaces_another_slot(self):
        hits = [self.hit("first"), self.hit("second"), self.hit("second")]
        exposed = {("c0001", "second", hits[1]["version"])}
        result, report = self.rank(hits, exposed=exposed, limit=1)
        self.assertEqual(result, hits)
        self.assertEqual(report["candidates"], 1)

    def test_signal_is_ephemeral(self):
        self.selected["c0001"]["aux"] = ('lemma first: "True" by (rule PrivateMethod)\n'
                                         'lemma second: "HiddenMarker" by simp')
        hits = [self.hit("first"), self.hit("second")]
        for field, channel, value in (("goal", "G", 1.), ("command", "C", .65),
                                      ("error", "C", .65), ("local", "L", 1.)):
            result, report = self.rank(hits, signal={field: "hidden_marker SECRET"})
            self.assertEqual(result, hits[::-1])
            self.assertEqual(report["hits"][0][channel], value)
            self.assertNotIn("SECRET", json.dumps(report))
        self.assertEqual(self.rank(hits, signal={"goal": "PrivateMethod"})[1]["hits"][0]["G"], 0.)
        cache = (self.home / "knowledge-graph.json").read_text()
        self.assertNotIn("SECRET", cache)
        self.assertNotIn("privatemethod", cache.lower())
        self.assertEqual(self.rank(hits)[0], hits)

    def test_cycles_are_frozen_for_targets_and_libraries(self):
        lib = dict(aux='lemma unsafe: "RareSignal" by simp', imports=["c0009"], arch=True)
        self.selected.update(c0009=item(), c0002=item("c0009", libraries=[lib]),
                             c0003=item("c0002", aux='lemma indirect: "RareSignal" by simp'))
        self.inv.by_id[self.target]["statement"] = 'lemma goal_9: "RareSignal"'
        hits = [self.hit("first"), self.hit("unsafe", library_name(lib)), self.hit("indirect", "c0003")]
        result, report = self.rank(hits)
        self.assertEqual(result, hits)
        self.assertEqual(report["candidates"], 1)
        for deps in (["c0003"], ["c0008"]):
            self.selected["c0009"]["imports"] = deps
            result, report = self.rank(hits)
            self.assertEqual(result, hits)
            self.assertEqual(report["fallback"], "invalid_selection")

    def test_incremental_replacement_invalidation_and_recovery(self):
        self.selected.update(c0002=item("c0001"), c0003=item("c0002", proof="using first by simp"))
        initial = graph.Graph(self.inv, self.selected)
        self.assertEqual(initial.stats["citations"], 1)
        self.assertEqual(initial.stats["refreshed"], 3)
        with patch.object(graph, "_project", side_effect=AssertionError("reparsed an unchanged source")):
            self.assertEqual(graph.Graph(self.inv, self.selected).stats["refreshed"], 0)
        self.selected["c0004"] = item()
        self.assertEqual(graph.Graph(self.inv, self.selected).stats["refreshed"], 1)
        self.selected["c0001"] = item(aux='lemma new: "True" by simp')
        after = graph.Graph(self.inv, self.selected)
        self.assertEqual(after.stats["citations"], 0)
        self.assertEqual(after.stats["refreshed"], 3)
        self.assertNotEqual(after.stats["snapshot_hash"], initial.stats["snapshot_hash"])
        del self.selected["c0002"], self.selected["c0003"]
        after = graph.Graph(self.inv, self.selected)
        self.assertEqual(after.stats["refreshed"], 0)
        path = self.home / "knowledge-graph.json"
        self.assertEqual(json.loads(path.read_bytes())["nodes"].keys(), self.selected.keys())
        path.write_text('{"partial"')
        recovered = graph.Graph(self.inv, self.selected)
        self.assertEqual(recovered.stats["refreshed"], 2)
        self.assertEqual(recovered.docs, after.docs)
        self.assertEqual(recovered.stats["snapshot_hash"], after.stats["snapshot_hash"])

    def test_concurrent_snapshots_never_share_unvalidated_versions(self):
        a = dict(self.selected)
        b = dict(c0001=item(aux='lemma replacement: "True" by simp'))
        expected = [project(self.inv, a), project(self.inv, b)] * 5
        with ProcessPoolExecutor(max_workers=3) as pool:
            actual = list(pool.map(project, [self.inv] * len(expected), [a, b] * 5))
        self.assertEqual(actual, expected)
        self.assertEqual(project(self.inv, b), expected[1])

    def test_only_top_eight_are_promoted_and_metadata_is_bounded(self):
        self.selected["c0001"]["aux"] = "\n".join(f'lemma law{i}: "Known" by simp' for i in range(60))
        self.inv.by_id[self.target]["statement"] = 'lemma target: "Known"'
        hits = [self.hit(f"law{i}") for i in reversed(range(60))]
        result, report = self.rank(hits, limit=60)
        self.assertEqual(result, hits[:-9:-1] + hits[:-8])
        self.assertEqual(len(report["hits"]), 50)
        self.assertEqual(report["candidates"], 60)
