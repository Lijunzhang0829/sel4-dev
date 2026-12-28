import copy
from types import SimpleNamespace
import unittest

from .work.native import digest, encode, library_name
from .work.usage_examples import mask_syntax, usage_examples


def item(*imports, proof="by simp", aux="", libraries=()):
    return dict(proof=proof, aux=aux, imports=list(imports), libraries=list(libraries))


class UsageExamples(unittest.TestCase):
    def setUp(self):
        self.inv = SimpleNamespace(by_id={f"c{i:04}": dict(name=f"goal_{i}") for i in range(1, 10)})
        self.selected = {"c0001": item(aux='lemma helper\': "True" by simp')}

    def hit(self, key="c0001", name="helper'"):
        version = digest(encode(self.selected[key])) if key in self.selected else key[8:]
        return dict(id=key, version=version, state="selected", name=name)

    def examples(self, *hits, limit=3):
        rows = usage_examples(self.inv, self.selected, hits or [self.hit()], limit=limit)
        return [h["examples"] for h in rows]

    def test_only_selected_and_matching_versions(self):
        self.selected["c0002"] = item("c0001", proof="by (rule helper')")
        hit = self.hit()
        hits = [dict(hit, state="planned"), hit, dict(hit, state="draft"),
                dict(hit, version="old"), dict(hit, id="c0003"), dict(hit, name="other")]
        before = copy.deepcopy((hits, self.selected))
        result = usage_examples(self.inv, self.selected, hits)
        self.assertEqual(before, (hits, self.selected))
        for new, old in zip(result, hits):
            self.assertIsNot(new, old)
            self.assertEqual({k: v for k, v in new.items() if k != "examples"}, old)
        self.assertEqual([len(h.get("examples", ())) for h in result], [0, 1, 0, 0, 0, 0])
        self.assertNotIn("examples", result[0])
        self.assertNotIn("examples", result[2])
        self.selected["c0001"]["proof"] = "by auto"
        self.assertEqual(self.examples(hit), [[]])
        del self.selected["c0002"]
        self.assertEqual(self.examples(), [[]])

    def test_main_auxiliary_and_multiline_context(self):
        self.selected["c0003"] = item("c0002", proof="using helper' by simp")
        self.selected["c0001"]["proof"] = "by (rule helper')"
        self.selected["c0002"] = item("c0001", proof="apply (rule wrapper[OF\n    Goal_c0001.goal_1])\n"
                                     "apply assumption\ndone",
                                     aux='lemma h: "True"\n apply (wp\n    other helper\')\n done')
        aux, main = self.examples(self.hit(), self.hit(name="goal_1"))
        self.assertEqual([e["relation"] for e in aux], ["direct", "local", "transitive"])
        self.assertEqual([e["consumer"] for e in aux], ["c0002", "c0001", "c0003"])
        self.assertEqual((aux[0]["field"], aux[0]["line"]), ("aux", 3))
        self.assertIn("apply (wp\n    other helper')", aux[0]["context"])
        self.assertEqual(len(main), 1)
        self.assertEqual((main[0]["field"], main[0]["line"]), ("proof", 2))
        self.assertIn("wrapper[OF\n    Goal_c0001.goal_1])\napply assumption", main[0]["context"])
        self.assertEqual(main[0]["version"], self.hit("c0002")["version"])
        self.assertEqual(main[0]["evidence"], "selected_syntax")

    def test_library_visibility_and_consumer(self):
        lib = dict(aux='theorem shared: "True" by (rule helper\')', arch=True, imports=["c0001"])
        key = library_name(lib)
        self.selected["c0002"] = item("c0001", libraries=[lib], proof=f"by (subst {key}.shared, simp)")
        self.selected["c0003"] = item("c0002", proof="using Arch.shared by simp")
        self.selected["c0004"] = item("c0001", proof="using shared by simp")
        helper, shared = self.examples(self.hit(), self.hit(key, "shared"))
        self.assertEqual([(e["consumer"], e["version"]) for e in helper], [(key, key[8:])])
        self.assertEqual([e["consumer"] for e in shared], ["c0002", "c0003"])
        self.assertEqual([e["relation"] for e in shared], ["direct", "transitive"])
        self.assertIn("subst", shared[0]["context"])
        old = self.hit(key, "shared")
        lib["aux"] = 'lemma replacement: "True" by simp'
        self.assertEqual(self.examples(old), [[]])

    def test_mask_comments_terms_cartouches_and_shadowed_names(self):
        self.selected["c0002"] = item("c0001", aux=r'''
            (* Outer (* nested *) apply (rule helper') *)
            text ‹apply (wp helper')›
            text \<open>using helper'\<close>
            lemma another: "True" by (simp add: helper'' ahelper' helper'_def)
            thm helper'
            ''', proof=r'''
            proof -
              have helper': "True" by simp
              show ?thesis using helper' by simp
            qed''')
        self.selected["c0003"] = item("c0001", proof='by (cases "helper\'", simp add: Other.helper\')')
        self.selected["c0004"] = item(proof="by (rule helper')")
        self.selected["c0005"] = item("c0001", proof="by (cases helper')")
        self.selected["c0006"] = item("c0001", proof="apply (rename_tac rv helper')\nby simp")
        self.inv.by_id["c0007"]["statement"] = 'lemma goal_7: assumes helper\': "True" shows "True"'
        self.selected["c0007"] = item("c0001", proof="using helper' by simp")
        self.assertEqual(self.examples(), [[]])
        self.selected["c0005"]["proof"] = "(* secret (* nested *) *)\nby (rule helper')"
        row, = self.examples()[0]
        self.assertNotIn("secret", row["context"])
        self.assertEqual(row["line"], 2)

    def test_self_declaration_forward_references_and_local_uses(self):
        self.selected["c0001"]["aux"] = '''
            lemma first: "True" by (rule helper')
            lemma helper': "True" by (rule helper')
            (* lemma fake: "True" by simp *)
        '''
        self.selected["c0001"]["proof"] = "by (rule goal_1)"
        self.selected["c0002"] = item("c0001", proof="by (rule fake)")
        self.assertEqual(self.examples(self.hit(), self.hit(name="goal_1"), self.hit(name="fake")),
                         [[], [], []])
        self.selected["c0001"]["aux"] += 'corollary last: "True" by (rule helper\')'
        example, = self.examples()[0]
        self.assertEqual(example["relation"], "local")
        self.assertIn("corollary last", example["context"])

    def test_ambiguous_short_name_is_skipped_even_for_a_single_hit(self):
        self.selected["c0002"] = item(aux='lemma helper\': "True" by simp')
        self.selected["c0003"] = item("c0001", "c0002", proof="by (rule helper')")
        self.assertEqual(self.examples(), [[]])
        self.selected["c0003"]["proof"] = "by (rule Goal_c0002.helper')"
        first, second = self.examples(self.hit(), self.hit("c0002"))
        self.assertFalse(first)
        self.assertEqual(second[0]["consumer"], "c0003")
        self.selected["c0003"]["proof"] = "using Goal_c0001.helper' Session.Goal_c0002.Arch.helper' by simp"
        first, second = self.examples(self.hit(), self.hit("c0002"))
        self.assertEqual(first[0]["consumer"], "c0003")
        self.assertEqual(second[0]["consumer"], "c0003")

    def test_mask_offsets_and_optional_cartouche_display(self):
        text = 'lemma name: ‹a\n\\<open>b\\<close>› "x\\\"y" (* nested (* z *) *)\n  by simp'
        code, display = mask_syntax(text, keep_cartouches=True)
        for view in (code, display, *mask_syntax(text)):
            self.assertEqual(list(map(len, view.splitlines())), list(map(len, text.splitlines())))
            self.assertNotIn("nested", view)
            self.assertTrue(view.endswith("by simp"))
        self.assertNotIn("‹", code)
        self.assertNotIn("‹", mask_syntax(text)[1])
        self.assertIn('‹a\n\\<open>b\\<close>› "x\\\"y"', display)

    def test_bounded_and_closed_snapshot(self):
        for i in range(2, 8):
            self.selected[f"c{i:04}"] = item("c0001", proof="apply (wp\n" + " x"*3000 +
                                             " helper'" + " y"*3000 + ")\ndone")
        self.assertEqual(self.examples(limit=0), [[]])
        rows, = self.examples(limit=1000)
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertLess(len(row["context"]), 600)
            self.assertIn("apply (wp", row["context"])
            self.assertIn("helper'", row["context"])
        self.selected["c0001"]["imports"] = ["c0008"]
        self.assertEqual(self.examples(), [[]])
        self.selected["c0001"]["imports"] = ["c0002"]
        self.assertEqual(self.examples(), [[]])
