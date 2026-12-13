"""Standalone unit tests for core Isabelle checker primitives.

Covers deferred dependency audit, Arch context reuse, Poly/ML heap integrity
verification and repair, typed premise structure probe generation, command
safety filtering, native batch audit binding, observation output rewriting,
and check protocol guards.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree as ET

from regen.checker import (
    batch_audit,
    check_protocol,
    checker_policy,
    deferred_audit,
    heap_integrity,
    native_fact_audit,
    observation_outputs,
    premise_structure,
    proof_batches,
)
from regen.checker.check_tasks import NativePreparationError
from regen.checker.isabelle_node_checker import IsabelleChecker


class DeferredAuditTests(unittest.TestCase):
    def test_defer_block_and_wrap_queue(self):
        sample_block = (
            "ML \\<open>\nlocal\n"
            "  val thm = @{thm TrueI};\n"
            "  val hex_digits = \"0123456789abcdef\";\n"
            "in\n"
            "  val _ = writeln \"ok\";\n"
            "  TextIO.closeOut stream;\n"
            "end\n\\<close>"
        )
        deferred = deferred_audit.defer_block(sample_block, "node:1")
        self.assertIn("regen_deferred_audits :=", deferred)
        self.assertIn("Deferred audit node:1: ", deferred)
        self.assertIn("val thm = @{thm TrueI};", deferred)

        theory = "theory Demo\nimports Main\nbegin\nlemma a: \"True\" by simp\nend\n"
        wrapped = deferred_audit.wrap_queue(theory)
        self.assertIn("val regen_deferred_audits = Unsynchronized.ref", wrapped)
        self.assertIn("DEFERRED_AUDIT_COMPLETE", wrapped)
        self.assertLess(
            wrapped.index("val regen_deferred_audits"),
            wrapped.index("lemma a:"),
        )
        self.assertLess(
            wrapped.index("lemma a:"),
            wrapped.index("DEFERRED_AUDIT_COMPLETE"),
        )

    def test_policy_resolution_rejects_unknown(self):
        self.assertEqual(deferred_audit.policy({}), deferred_audit.LEGACY)
        self.assertEqual(
            deferred_audit.policy({"audit_policy": deferred_audit.DEFERRED}),
            deferred_audit.DEFERRED,
        )
        with self.assertRaises(ValueError):
            deferred_audit.policy({"audit_policy": "unknown-v9"})


class ArchContextReuseTests(unittest.TestCase):
    def test_arch_reuse_merges_adjacent_plain_lemmas_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checker = IsabelleChecker(
                run_dir=root / "run",
                work_dir=root / "work",
                image="fake-image",
                l4v_dir=root,
                semantic_workspace=root,
                heaps_dir=root,
                complete_context_policy=checker_policy.ARCH_REUSE_CONTEXT,
            )
            graph = {
                "revision": 1,
                "nodes": [
                    {
                        "id": "n1",
                        "name": "a",
                        "role": "helper",
                        "statement": 'lemma a: "True"',
                        "context": ["context begin interpretation Arch ."],
                    },
                    {
                        "id": "n2",
                        "name": "b",
                        "role": "helper",
                        "statement": 'lemma b: "True"',
                        "context": ["context begin interpretation Arch ."],
                    },
                    {
                        "id": "n3",
                        "name": "c",
                        "role": "helper",
                        "statement": 'lemma c[simp]: "True"',
                        "context": ["context begin interpretation Arch ."],
                    },
                ],
                "execution_order": ["n1", "n2", "n3"],
            }
            proofs = {"n1": "by simp", "n2": "by simp", "n3": "by simp"}
            reused = checker._source(
                graph, proofs, theory_name="Demo", reuse_arch_context=True
            )
            # n1 and n2 share one Arch interpretation; n3 carries [simp] so gets its own barrier
            self.assertEqual(reused.count("interpretation Arch ."), 2)
            self.assertIn("Proof_Context.transfer_facts", reused)

            isolated = checker._source(
                graph, proofs, theory_name="Demo", reuse_arch_context=False
            )
            self.assertEqual(isolated.count("interpretation Arch ."), 3)


class HeapIntegrityTests(unittest.TestCase):
    def test_require_loadable_detects_polyml_relocation_failure(self):
        heap_integrity.require_loadable({"returncode": 1, "diagnostic": "normal proof failure"})
        with self.assertRaises(NativePreparationError):
            heap_integrity.require_loadable(
                {
                    "returncode": 134,
                    "diagnostic": "savestate.cpp:42: LoadRelocate::RelocateAddress: Assertion `ok' failed",
                }
            )

    def test_verify_parents_quarantines_and_repairs_corrupted_heap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source_heaps"
            target = root / "target_heaps"
            receipt = root / "receipts"
            (source / "polyml-5.9").mkdir(parents=True)
            (target / "polyml-5.9").mkdir(parents=True)
            (source / "polyml-5.9" / "Semantic_Base").write_bytes(b"GOOD_HEAP_BYTES")
            (target / "polyml-5.9" / "Semantic_Base").write_bytes(b"CORRUPT_BYTES")
            expected = heap_integrity.manifest(source)

            repairs = heap_integrity.verify_parents(
                source, target, expected, receipt_dir=receipt
            )
            self.assertEqual(len(repairs), 1)
            self.assertEqual(
                (target / "polyml-5.9" / "Semantic_Base").read_bytes(),
                b"GOOD_HEAP_BYTES",
            )
            self.assertTrue(Path(repairs[0]["quarantine"]).is_file())
            self.assertEqual(
                heap_integrity.verify_parents(
                    source, target, expected, receipt_dir=receipt
                ),
                [],
            )


class CommandSafetyAndAuditTests(unittest.TestCase):
    def test_safe_text_blocks_unsafe_commands_and_allows_comments(self):
        proof_batches._safe_text('(* sorry axiomatization ML *)\nby (simp add: foo)')
        for bad in ("sorry", "oops", "axiomatization foo where bar", "ML \\<open>1\\<close>", "oracle x"):
            with self.assertRaises(ValueError):
                proof_batches._safe_text(bad)

    def test_validate_native_audit_checks_exact_bindings(self):
        prefix = 'lemma p: "True" by simp\n'
        delta = 'lemma d: "True" by simp\n'
        imports = ["Main"]
        names = ["d"]
        root = ET.Element("batch_audit", {"version": "2", "worker": "w1", "request": "1", "theory": "Demo"})
        ET.SubElement(root, "prefix").text = prefix
        ET.SubElement(root, "delta").text = delta
        imp_el = ET.SubElement(root, "imports")
        for imp in imports:
            ET.SubElement(imp_el, "import").text = imp
        facts_el = ET.SubElement(root, "facts")
        for name in names:
            ET.SubElement(facts_el, "fact").text = name
        raw = ET.tostring(root, encoding="unicode")
        check = {
            "worker": "w1",
            "request_id": 1,
            "audit_content": raw,
            "audit_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        }
        parsed_v2 = batch_audit.validate_native_audit(
            check, prefix=prefix, delta=delta, names=names, imports=imports, label="Demo"
        )
        self.assertEqual(parsed_v2["version"], "2")
        self.assertEqual(parsed_v2["dependency_status"], "uncollected")
        self.assertEqual(parsed_v2["fact_dependencies"]["d"]["status"], "uncollected")
        with self.assertRaises(ValueError):
            batch_audit.validate_native_audit(
                check, prefix=prefix, delta=delta, names=names, imports=imports, label="WrongTheory"
            )

        root_v3 = ET.Element("batch_audit", {"version": "3", "worker": "w1", "request": "2", "theory": "Demo"})
        ET.SubElement(root_v3, "prefix").text = prefix
        ET.SubElement(root_v3, "delta").text = delta + 'lemma e: "True" using d by simp\n'
        imp_v3 = ET.SubElement(root_v3, "imports")
        ET.SubElement(imp_v3, "import").text = "Main"
        facts_v3 = ET.SubElement(root_v3, "facts")
        ET.SubElement(facts_v3, "fact").text = "d"
        ET.SubElement(facts_v3, "fact").text = "e"
        deps_v3 = ET.SubElement(root_v3, "dependencies")
        ET.SubElement(deps_v3, "target", {"name": "d", "exported": "Demo.d"})
        t_e = ET.SubElement(deps_v3, "target", {"name": "e", "exported": "Demo.e"})
        ET.SubElement(t_e, "dep", {"canonical_name": "Demo.d", "fact_index": "0"})
        raw_v3 = ET.tostring(root_v3, encoding="unicode")
        check_v3 = {
            "worker": "w1",
            "request_id": 2,
            "audit_content": raw_v3,
            "audit_sha256": hashlib.sha256(raw_v3.encode()).hexdigest(),
        }
        parsed_v3 = batch_audit.validate_native_audit(
            check_v3,
            prefix=prefix,
            delta=delta + 'lemma e: "True" using d by simp\n',
            names=["d", "e"],
            imports=["Main"],
            label="Demo",
            expected_version="3",
        )
        self.assertEqual(parsed_v3["dependency_status"], "audited")
        self.assertEqual(parsed_v3["fact_dependencies"]["d"]["status"], "audited_empty")
        self.assertEqual(parsed_v3["fact_dependencies"]["d"]["dependencies"], [])
        self.assertEqual(parsed_v3["fact_dependencies"]["e"]["status"], "audited_nonempty")
        self.assertEqual(
            parsed_v3["fact_dependencies"]["e"]["dependencies"],
            [{"canonical_name": "Demo.d", "fact_index": 0}],
        )
        self.assertEqual(parsed_v3["signature_status"], "uncollected")

        root_v4 = ET.Element("batch_audit", {"version": "4", "worker": "w1", "request": "3", "theory": "Demo"})
        ET.SubElement(root_v4, "prefix").text = prefix
        ET.SubElement(root_v4, "delta").text = delta
        imp_v4 = ET.SubElement(root_v4, "imports")
        ET.SubElement(imp_v4, "import").text = "Main"
        facts_v4 = ET.SubElement(root_v4, "facts")
        ET.SubElement(facts_v4, "fact").text = "d"
        deps_v4 = ET.SubElement(root_v4, "dependencies")
        ET.SubElement(deps_v4, "target", {"name": "d", "exported": "Demo.d"})
        sigs_v4 = ET.SubElement(root_v4, "signatures")
        sig_t = ET.SubElement(sigs_v4, "target", {"name": "d", "exported": "Demo.d"})
        thm_el = ET.SubElement(sig_t, "thm", {
            "index": "0",
            "prop_digest": "isabelle-term-yxml-sha1:" + ("b" * 40),
            "concl_head": "HOL.eq",
            "prem_count": "1",
        })
        ET.SubElement(thm_el, "const", {"name": "HOL.eq"})
        ET.SubElement(thm_el, "type", {"name": "Nat.nat"})
        raw_v4 = ET.tostring(root_v4, encoding="unicode")
        check_v4 = {
            "worker": "w1",
            "request_id": 3,
            "audit_content": raw_v4,
            "audit_sha256": hashlib.sha256(raw_v4.encode()).hexdigest(),
        }
        parsed_v4 = batch_audit.validate_native_audit(
            check_v4, prefix=prefix, delta=delta, names=["d"],
            imports=["Main"], label="Demo", expected_version="4",
        )
        self.assertEqual(parsed_v4["version"], "4")
        self.assertEqual(parsed_v4["signature_status"], "audited")
        self.assertEqual(parsed_v4["fact_signatures"]["d"]["thms"][0]["concl_head"], "HOL.eq")
        self.assertEqual(parsed_v4["fact_signatures"]["d"]["thms"][0]["consts"], ["HOL.eq"])
        self.assertEqual(parsed_v4["fact_signatures"]["d"]["thms"][0]["types"], ["Nat.nat"])


class ObservationAndPremiseStructureTests(unittest.TestCase):
    def test_observation_outputs_rewrites_declared_literals_only(self):
        src = 'val out = TextIO.openOut "/symbol-output/structure.tsv";'
        executed, meta = observation_outputs.worker_source(src, ("structure.tsv",), 7)
        self.assertIn("/worker/7.structure.tsv", executed)
        self.assertEqual(meta["policy"], observation_outputs.POLICY)
        with self.assertRaises(ValueError):
            observation_outputs.worker_source(src, ("other.tsv",), 7)

    def test_premise_structure_source_embeds_pattern_match_ml(self):
        node = {"id": "g1", "name": "g", "statement": 'lemma g: "True"', "context": []}
        rendered = premise_structure.source(
            node,
            ["Main"],
            [
                {
                    "record_id": "rec:1",
                    "canonical_name": "HOL.TrueI",
                    "proposition_digest": "isabelle-term-yxml-sha1:" + ("a" * 40),
                }
            ],
            "Probe",
        )
        self.assertIn("Pattern.match", rendered)
        self.assertIn("Sign.typ_match", rendered)
        self.assertIn("Term_XML.Encode.term_raw", rendered)

    def test_native_fact_audit_generates_unique_export_resolution(self):
        ml = native_fact_audit.target_resolution_ml("my_lemma")
        self.assertIn("Global_Theory.facts_of", ml)
        self.assertIn("Local_Theory", ml)
        self.assertIn("my_lemma", ml)

    def test_check_protocol_descriptor_and_timeout_bounds(self):
        desc = check_protocol.descriptor()
        self.assertEqual(desc["name"], check_protocol.NAME)
        self.assertEqual(desc["total_timeout_seconds"], 300)
        self.assertFalse(desc["proof_worker_reuse"])


if __name__ == "__main__":
    unittest.main()
