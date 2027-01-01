import hashlib
import json
from graphlib import CycleError
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from regen.v5.__main__ import prepare
from regen.v5.theory_plan import plan, validate
from regen.v5.theory_layout import refine
from regen.v5.offline_reuse.theory_replay import shuffled


def example():
    contracts = [dict(id=f"c{i:04}", name=name, statement=f'lemma {name}: "{op} x"',
                      context=[], proof="NEVER_INCLUDE", owner="secret")
                 for i, (name, op) in enumerate([
                     ("setObject_left", "write_object"),
                     ("setObject_right", "write_object"),
                     ("readCap_left", "lookup_cap"),
                     ("readCap_right", "lookup_cap")], 1)]
    return dict(contracts=contracts, base_import="Semantic_Base.Semantic_Root")


class Planning(unittest.TestCase):
    def test_conservative_default(self):
        self.assertEqual(plan(example()),plan(example(),min_similarity=0.65))
        self.assertEqual(len(plan(example())["theories"]),4)

    def test_only_declarations(self):
        bench = example()
        proposal = plan(bench, max_size=2, min_similarity=0.25)
        self.assertEqual([t["contract_ids"] for t in proposal["theories"]],
                         [["c0001", "c0002"], ["c0003", "c0004"]])
        bench["contracts"].reverse()
        for r in bench["contracts"]:
            r.update(proof="other", imports=["hidden"], owner="other")
        self.assertEqual(plan(bench, max_size=2, min_similarity=0.25), proposal)
        self.assertNotIn("NEVER_INCLUDE", json.dumps(proposal))
        self.assertEqual(len(plan(bench, max_size=1)["theories"]), 4)

    def test_boundaries(self):
        bench = example()
        proposal = plan(bench,min_similarity=0.25)
        bench["contracts"][0]["context"] = ["context begin interpretation Arch ."]
        with self.assertRaises(ValueError):
            validate(bench, proposal)
        self.assertEqual(len(plan(bench,min_similarity=0.25)["theories"]), 3)
        bench["contracts"][2]["name"] = bench["contracts"][3]["name"]
        self.assertEqual(len(plan(bench,min_similarity=0.25)["theories"]), 4)
        bench["contracts"].append(bench["contracts"][0])
        with self.assertRaises(ValueError):
            plan(bench)

    def test_invalid_proposals(self):
        for edit in [dict(contract_ids=["c0001"]), dict(contract_ids=["c0001","c0003"]),
                     dict(name="Semantic_Root"), dict(suggested_imports=["unknown"])]:
            data = example()
            proposal = plan(data,min_similarity=0.25)
            proposal["theories"][0].update(edit)
            with self.assertRaises(ValueError):
                validate(data, proposal)

    def test_library_cycle(self):
        graph = {"a": set(), "lib": {"a"}, "b": {"lib"}}
        result = refine([["a","b"],["lib"]], graph, None)
        self.assertIsNone(result["proposed"])
        self.assertEqual(len(result["groups"]), 3)
        self.assertEqual(result["rejected_pair_attempts"], {"cycle": 1})

    def test_downstream_visibility(self):
        graph = {"a": set(), "b": {"a"}, "c": {"a"}}
        groups = [["a","b"],["c"]]
        strict = refine(groups, graph)
        self.assertEqual(len(strict["groups"]), 3)
        self.assertEqual(strict["max_extra"], 0)
        bounded = refine(groups, graph, 1)
        self.assertEqual(bounded["groups"]["a"], ["a", "b"])
        self.assertEqual(bounded["total_extra"], 1)
        self.assertEqual(bounded["serial_path"], 3)
        self.assertEqual(bounded["imports"]["c"], ["a"])

    def test_invalid_graphs(self):
        with self.assertRaises(CycleError):
            refine([["a","b"]], {"a":{"b"}, "b":{"a"}})
        with self.assertRaises(ValueError):
            refine([["a"]], {"a":{"b"}})
        with self.assertRaises(ValueError):
            refine([["a"],["a"]], {"a":set()})

    def test_control(self):
        data = example()["contracts"]
        data[0]["context"] = ["context begin"]
        groups = [["c0001"],["c0002","c0003","c0004"]]
        control = shuffled(groups, data, 123)
        self.assertEqual(control[0], groups[0])
        self.assertCountEqual(control[1], groups[1])

    def test_agent_partition(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root/"input.json"
            bench = example()
            src.write_text(json.dumps(bench))
            specs = {r["id"]: dict(name=r["name"], exact_statement=r["statement"],
                                   contract_owned_context=r["context"]) for r in bench["contracts"]}
            packages = {"CapOperations": dict(required_base_import=bench["base_import"],
                        contract_ids=list(specs), rationale="NEVER_INCLUDE")}
            (root/"plan-summary.json").write_text(json.dumps(dict(plan_id="test", fixed_specs=4,
                                                                  planning={"model":"sample"})))
            with patch("regen.management.recovery.read_bundle", return_value=("test", packages, specs)):
                prepare(src, root/"valid", agent_plan=root)
                raw = (root/"valid/task/theory-plan.json").read_text()
                self.assertNotIn("NEVER_INCLUDE", raw)
                self.assertEqual(json.loads(raw)["theories"][0]["contract_ids"], list(specs))
                specs["c0001"]["exact_statement"] += " changed"
                with self.assertRaisesRegex(ValueError, "Changed declaration"):
                    prepare(src, root/"invalid", agent_plan=root)
                self.assertFalse((root/"invalid").exists())
                with self.assertRaises(ValueError):
                    prepare(src, root/"two", agent_plan=root, theory_plan=root)

    def test_stage_and_board(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root/"input.json"
            src.write_text(json.dumps(example()))
            prepare(src, root/"baseline")
            bench = root/"baseline/task/benchmark.json"
            self.assertFalse((bench.parent/"theory-plan.json").exists())
            directory = root/"plan"
            import sys
            subprocess.run([sys.executable, "-B", "-m", "regen.v5.theory_plan",
                            bench, directory, "--min-similarity", "0.25"], check=True, stdout=subprocess.PIPE)
            for n in (1, 2, 3):
                stage = root/str(n)
                prepare(src, stage, theory_plan=directory)
                self.assertEqual((stage/"task/benchmark.json").read_bytes(), bench.read_bytes())
                work = stage/"work"
                syn = work/"synthetic"
                syn.mkdir()
                shutil.copyfile(bench, syn/"contracts.json")
                shutil.copyfile(stage/"task/theory-plan.json", syn/"theory-plan.json")
                workers = ["main","a","b"][:n]
                def pm(*args):
                    return subprocess.check_output([work/"pm", "--synthetic", *args], cwd=work)
                pm("plan", *workers)
                board = json.loads((work/"state/synthetic/board.json").read_bytes())
                self.assertEqual(set(board["owners"].values()), set(workers))
                self.assertEqual(board["events"][0]["theory_plan_sha256"],
                                 hashlib.sha256((directory/"plan.json").read_bytes()).hexdigest())
                self.assertIn(b"planned_theory", pm("tasks","main"))
                prev = board["theory_of"]["c0001"]
                dest = board["theory_of"]["c0003"]
                actor = board["owners"]["c0001"]
                args = ("regroup", actor, "c0001", dest, "--from", prev, "--reason", "shared fact")
                pm(*args)
                revised = json.loads((work/"state/synthetic/board.json").read_bytes())
                self.assertEqual(revised["owners"], board["owners"])
                self.assertEqual(revised["theory_of"]["c0001"], dest)
                self.assertEqual(revised["events"][-1]["reason"], "shared fact")
                with self.assertRaises(subprocess.CalledProcessError):
                    subprocess.check_output([work/"pm", "--synthetic", *args], cwd=work,
                                            stderr=subprocess.STDOUT)
                if n <= 2:
                    self.assertEqual(board["owners"]["c0001"],board["owners"]["c0002"])
                self.assertFalse((work/"state/synthetic/selected.json").exists())
            (directory/"plan.json").write_text("{}")
            with self.assertRaises(ValueError):
                prepare(src, root/"mutated", theory_plan=directory)
            self.assertFalse((root/"mutated").exists())


    def test_render_preserves_proof_bodies(self):
        from regen.v5.offline_reuse.theory_replay import render_groups
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root/"log/cutoff/repo"
            src.mkdir(parents=True)
            for i in range(1, 4):
                (src/f"Goal_c000{i}.thy").write_text(
                    f'theory Goal_c000{i}\nimports Main\nbegin\n'
                    f'lemma demo_{i}: "True" by simp\nend\n')
            graph = {"c0001": set(), "c0002": {"c0001"}, "c0003": {"c0002"}}
            layout = refine([["c0002","c0001"],["c0003"]], graph)
            render_groups(root, example(), layout, root/"out")
            body = (root/"out/Bundle_c0001.thy").read_text()
            self.assertLess(body.index("demo_1"), body.index("demo_2"))
            self.assertEqual(body.count('by simp'), 2)
            self.assertIn("Bundle_c0001", (root/"out/Goal_c0003.thy").read_text())
            self.assertNotIn("Goal_c0002", (root/"out/ROOT").read_text())

    def test_complete_link_bound(self):
        data = example()
        for r in data["contracts"][:3]:
            r["statement"] = "lemma unit: shared_keyword"
        groups = plan(data, max_size=2, min_similarity=0.01)["theories"]
        self.assertEqual(max(len(g["contract_ids"]) for g in groups), 2)
        with self.assertRaises(ValueError):
            plan(data, min_similarity=0)
        with self.assertRaises(ValueError):
            refine([], {}, -1)

    def test_admission_checks_before_native_work(self):
        from regen.v5.theory_plan import preflight
        data = example()
        with self.assertRaises(ValueError):
            preflight(data, plan(data), None, None, batch_size=1, jobs=0, threads=1, memory_mb=1024)
