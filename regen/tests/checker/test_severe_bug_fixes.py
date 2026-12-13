"""Regression tests for severe correctness and crash fixes (BUG-01 .. BUG-12)."""
from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from regen.checker import (
    checker_policy,
    heap_integrity,
    premise_structure,
    proof_batches,
    result_scope,
    seal_evidence,
)
from regen.checker._runtime_io import digest, freeze_evidence
from regen.checker.batch_checker import BatchWorker, body
from regen.checker.check_executor import CURRENT_RESOURCES, CheckExecutor, NativeResources
from regen.checker.check_protocol import PROTOCOL
from regen.checker.contract_refutation import check_refutation, render_refutation
from regen.checker.isabelle_node_checker import (
    IsabelleChecker,
    declaration,
    parse_proof_dependencies,
    proof_dependency_audit_ml,
)


def _encode_tsv_row(tag: str, *fields: str) -> str:
    return "\t".join([tag, *(field.encode("utf-8").hex() for field in fields)])


class CommandSafetyRegressionTests(unittest.TestCase):
    """BUG-01: cartouche/backtick/verbatim lexing and complete unsafe blocklist."""

    def test_cartouche_verbatim_and_backtick_cannot_hide_unsafe_commands(self):
        bypasses = [
            '\\<comment> \\<open>"\\<close>\nML_prf \\<open>OS.Process.exit OS.Process.success\\<close>\n\\<comment> \\<open>"\\<close>',
            '‹"›\nML \\<open>1\\<close>\n‹"›',
            '{*"*}\nML \\<open>1\\<close>\n{*"*}',
            '`"`\nsorry\n`"`',
            'by simp\ndeclaration \\<open>fn _ => I\\<close>',
            'by simp\nsyntax_declaration \\<open>fn _ => I\\<close>',
            'by simp\nparse_translation \\<open>[]\\<close>',
            'by (raw_tactic \\<open>all_tac\\<close>)',
            'by simp\ncode_printing constant foo \\<rightharpoonup> (SML) "1"',
            'by simp\nnotepad begin end',
            'by simp\nusing [[quick_and_dirty]]',
        ]
        contract = {"contract_id": "c1", "exact_statement": 'lemma c: "True"'}
        node = {"statement": 'lemma c: "True"', "context": []}
        for payload in bypasses:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    proof_batches._safe_text(payload)
                with self.assertRaises(ValueError):
                    render_refutation(
                        contract, payload, ["Main"],
                        theory_name="Refutation_" + "a" * 32,
                        audit_path="/audit-output/refutation.xml",
                    )
                with self.assertRaises(ValueError):
                    declaration(node, payload)

    def test_unclosed_and_unmatched_cartouches_rejected(self):
        for bad in ("have \\<open>x = y", "by simp \\<close>", "have ‹x = y", "by simp ›", "by simp *)"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                proof_batches._safe_text(bad)

    def test_valid_isar_with_cartouches_and_parenthesized_use_still_allowed(self):
        valid = (
            '(* comment with sorry and ML *)\n'
            'proof -\n'
            '  have \\<open>x = "y"\\<close> by (use foo in simp)\n'
            '  show ?thesis by auto\n'
            'qed'
        )
        proof_batches._safe_text(valid)
        declaration({"statement": 'lemma ok: "True"', "context": []}, valid)


class SketchValidationRegressionTests(unittest.TestCase):
    """BUG-02: sketch input validation, ML binding, oops/oracle/consolidate guards."""

    def _fake_worker(self, root: Path):
        worker = object.__new__(BatchWorker)
        worker.root = root
        worker.name = "regen-batch-test"
        worker.index = 0
        worker.base = "\n"
        worker.pending = None
        worker.closed = False
        worker.checker = SimpleNamespace(batch_candidate_timeout=30)
        worker.transaction = lambda *a, **kw: ("CONDITIONAL", "ok")
        return worker

    def test_check_sketch_rejects_bad_admitted_names_and_unsafe_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = self._fake_worker(Path(tmp))
            valid_src = 'theory T\nbegin\n\nlemma t: "True" by simp\nend\n'
            for bad_names in ([""], ["h1\nh2"], ["h1", "h1"], ["bad name"]):
                with self.subTest(bad_names=bad_names), self.assertRaises(ValueError):
                    worker.check_sketch(valid_src, bad_names)
            for bad_body in (
                'lemma t: "False" oops',
                'lemma t: "True" by simp\nML \\<open>1\\<close>',
                'lemma t: "True" by simp\ndeclaration \\<open>fn _ => I\\<close>',
                '\\<comment> \\<open>"\\<close>\nML_prf \\<open>1\\<close>\n\\<comment> \\<open>"\\<close>',
            ):
                src = f"theory T\nbegin\n\n{bad_body}\nend\n"
                with self.subTest(bad_body=bad_body), self.assertRaises(ValueError):
                    worker.check_sketch(src, [])

    def test_check_sketch_handles_corrupt_proof_state_and_tracks_closed_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = self._fake_worker(root)
            (root / "1.proof-state.xml").write_text("<broken-xml")

            def tx(*args, **kwargs):
                worker.index += 1
                worker.closed = True
                return "TIMEOUT\nCandidate timed out", "log"

            worker.transaction = tx
            with patch("regen.checker.native_check_receipt.native_check_receipt", return_value={}):
                result = worker.check_sketch('theory T\nbegin\n\nlemma t: "True" by simp\nend\n', [])
            self.assertEqual(result["native_proof_state_full"]["origin"], "unavailable")
            self.assertIs(result["worker_preserved"], False)

    def test_batch_checker_ml_enforces_helper_binding_oops_consolidate_and_oracles(self):
        ml = (Path(__file__).parents[2] / "checker" / "batch_checker.ML").read_text()
        self.assertIn("match_admitted_export", ml)
        self.assertIn('"oops"', ml)
        sketch = ml[ml.index('else if read (stem ^ ".action") = "sketch"'):ml.index('else if read (stem ^ ".action") <> "check"')]
        self.assertIn("Thm.consolidate", sketch)
        self.assertIn("Thm_Deps.all_oracles", sketch)
        self.assertIn("Facts.dest_static", sketch)


class StandaloneAndSealAuditRegressionTests(unittest.TestCase):
    """BUG-03, BUG-04, BUG-06: standalone entry points, oracle/axiom audits, linear imports."""

    def test_standalone_proof_batches_prepare_check_and_validate_commit(self):
        package = {
            "theory": "Demo",
            "file_slot": "Demo.thy",
            "contracts": [
                {"id": "c1", "name": "c1", "role": "contract", "statement": 'lemma c1: "True"', "context": [], "dependencies": []},
            ],
        }
        old_graph = {
            "run_id": "run-1",
            "revision": 1,
            "theory": "Demo",
            "file_slot": "Demo.thy",
            "nodes": list(package["contracts"]),
            "execution_order": ["c1"],
            "contract_routes": {},
        }
        old_state = {"status": "open", "graph": old_graph, "proofs": {}, "accepted_order": []}
        proposal = {"proofs": {"c1": "by simp"}, "reason": "prove c1"}
        candidate = proof_batches.prepare_batch(package, old_state, proposal)
        self.assertEqual(candidate["accepted_order"], ["c1"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            class FakeColdChecker:
                work_dir = root
                batch_incremental = False
                batch_candidate_timeout = 30

                def imports(self):
                    return ["Main"]

                def _check(self, source, label, timeout=None):
                    p = root / f"{label}.thy"
                    p.write_text(source)
                    log = p.with_suffix(".log")
                    log.write_text("ok\n")
                    return {"verdict": "green", "returncode": 0, "source": str(p), "log": str(log), "wall_ms": 5}

            with patch.dict("sys.modules", {"regen.planning.batch_routes": None, "regen.planning.proof_graph": None}):
                ev = proof_batches.check_batch(FakeColdChecker(), old_state, candidate)
            self.assertEqual(ev["node_results"][0]["node_id"], "c1")
            self.assertEqual(ev["node_results"][0]["status"], "audited_green")
            proof_batches.validate_batch_commit(old_state, candidate, ev)

    def test_standalone_checker_policy_and_committed_prefix_source(self):
        binding = checker_policy.new_outcome_policy_binding()
        self.assertEqual(binding["contract_outcome_policy"], checker_policy.CONTRACT_OUTCOME_POLICY)

        renderer = object.__new__(IsabelleChecker)
        renderer.imports = lambda: ["Main"]
        renderer.base_session = "Semantic_Base"
        graph = {
            "nodes": [
                {"id": "n1", "name": "a", "statement": 'lemma a: "True"', "dependencies": []},
                {"id": "n2", "name": "b", "statement": 'lemma b: "True"', "dependencies": ["n1"]},
            ],
            "execution_order": ["n1", "n2"],
            "accepted_order": ["n1"],
            "context_policy": "committed-prefix-v1",
        }
        src = renderer._source(graph, {"n1": "by simp", "n2": "by simp"}, theory_name="T", target="n2")
        self.assertIn('lemma a: "True"', src)
        self.assertIn('lemma b: "True"', src)

    def test_seal_validation_standalone_zero_oracles_and_linear_imports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checker = IsabelleChecker(
                root / "run", root / "work",
                l4v_dir=root, semantic_workspace=root, heaps_dir=root,
                previous_theories=["T1", "T2"], import_all_previous=False,
            )
            graph = {
                "theory": "T3",
                "file_slot": "T3.thy",
                "revision": 1,
                "nodes": [{"id": "n1", "name": "a", "role": "contract", "statement": 'lemma a: "True"', "dependencies": []}],
                "execution_order": ["n1"],
            }
            proofs = {"n1": "by simp"}
            state = {"graph": graph, "proofs": proofs, "accepted_order": ["n1"], "status": "sealed"}

            # Verify audit source checks both oracles and baseline axioms (BUG-04)
            audit_src = checker.complete_audit_source(graph, proofs)
            self.assertIn("Thm_Deps.all_oracles", audit_src)
            self.assertIn("ORACLE_COUNT", audit_src)
            self.assertIn("regen_audit_baseline_axioms", audit_src)

            raw_tsv = root / "deps.tsv"
            raw_tsv.write_text(
                "\n".join([
                    _encode_tsv_row("THM_DEP", "HOL.TrueI", "0"),
                    _encode_tsv_row("HAS_SKIP_PROOF", "false"),
                    _encode_tsv_row("ORACLE_COUNT", "0"),
                ]) + "\n"
            )
            parsed = parse_proof_dependencies(raw_tsv, node_id="n1")
            self.assertEqual(parsed["oracle_count"], 0)

            complete_src = checker._complete_theory_source(graph, proofs, theory_name="Complete_T3", diagnostic_markers=True)
            published_src = checker.complete_source(graph, proofs, theory_name="T3")
            expected_root = "\n".join([
                "session Generated_Refine = Semantic_Base +",
                "  sessions", "    Lib", "    CorresK", "    AInvs",
                "  theories", "    T1", "    T2", "",
                'session Sealed_Refine in "sealed-session" = Generated_Refine +',
                "  sessions Lib CorresK AInvs", "  theories", "    T3", "",
            ])
            raw_evidence = {
                "source_text": published_src,
                "source_hash": digest(published_src),
                "complete": {
                    "verdict": "green", "returncode": 0,
                    "source_content": complete_src, "source_sha256": hashlib.sha256(complete_src.encode()).hexdigest(),
                    "log_content": "ok", "log_sha256": hashlib.sha256(b"ok").hexdigest(),
                },
                "dependencies": {
                    "verdict": "green", "returncode": 0,
                    "source_content": audit_src, "source_sha256": hashlib.sha256(audit_src.encode()).hexdigest(),
                    "log_content": "ok", "log_sha256": hashlib.sha256(b"ok").hexdigest(),
                    "complete_theory_audit": {
                        "proof_dependencies": {"n1": parsed},
                        "proof_dependency_paths": {"n1": {"raw": str(raw_tsv)}},
                    },
                },
                "build": {
                    "verdict": "green", "returncode": 0,
                    "log_content": "ok", "log_sha256": hashlib.sha256(b"ok").hexdigest(),
                    "session": "Sealed_Refine",
                    "theories": ["T1", "T2", "T3"],
                    "source_files": {"T1": "theory T1", "T2": "theory T2", "T3": published_src},
                    "root_content": expected_root,
                    "root_sha256": hashlib.sha256(expected_root.encode()).hexdigest(),
                },
                "impact": {"verdict": "pass", "theory": "T3", "graph_revision": 1},
            }
            bound = seal_evidence.bind_seal(state, raw_evidence, checker)
            state["seal_id"] = "theory-seal:" + digest(bound)[:20]
            # Must succeed standalone AND with import_all_previous=False on 2 providers!
            seal_evidence.validate_seal(state, bound)

            # Mutate ORACLE_COUNT to 1 -> must fail closed!
            bad_raw = "\n".join([
                _encode_tsv_row("THM_DEP", "HOL.TrueI", "0"),
                _encode_tsv_row("HAS_SKIP_PROOF", "false"),
                _encode_tsv_row("ORACLE_COUNT", "1"),
            ]) + "\n"
            bad_bound = dict(bound)
            bad_bound["dependency_receipts"] = {
                "n1": {"raw_content": bad_raw, "raw_sha256": hashlib.sha256(bad_raw.encode()).hexdigest()}
            }
            bad_state = {**state, "seal_id": "theory-seal:" + digest(bad_bound)[:20]}
            with self.assertRaisesRegex(ValueError, "zero-oracle"):
                seal_evidence.validate_seal(bad_state, bad_bound)

    def test_result_scope_verifier_path_standalone_error(self):
        with self.assertRaises(ValueError):
            result_scope.environment_bundle(
                [{"contract_id": "c1", "exact_statement": 'lemma c: "True"'}],
                {"passed": True, "records": {"c1": {}}},
                "ctx",
                parameter_instance_evidence={},
            )


class BatchCheckpointAndRuntimeRegressionTests(unittest.TestCase):
    """BUG-05, BUG-07, BUG-08, BUG-09, BUG-10, BUG-11, BUG-12 & D-08/09/12."""

    def test_batch_checkpoint_line_numbers_align_with_isabelle_and_filter_captured(self):
        s0 = (
            'theory Demo\n  imports\n    "Main"\nbegin\n\n'
            'lemma a: "True" by simp\n'
            'ML \\<open>writeln ("REGEN_TIMING_END n1 " ^ Time.toString (Time.now ()))\\<close>\n\n'
            'end\n'
        )
        s1 = (
            'theory Demo\n  imports\n    "Main"\nbegin\n\n'
            'lemma a: "True" by simp\n'
            'ML \\<open>writeln ("REGEN_TIMING_END n1 " ^ Time.toString (Time.now ()))\\<close>\n'
            'lemma b: "True"\n  by (\n    simp\n  )\n'
            'ML \\<open>writeln ("REGEN_TIMING_END n2 " ^ Time.toString (Time.now ()))\\<close>\n\n'
            'end\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            w = object.__new__(BatchWorker)
            w.root = Path(tmp)
            w.base = body(s0)
            w._write_checkpoints("1", s1)
            recorded = int((w.root / "1.checkpoint_lines").read_text().splitlines()[-1])
            suffix = body(s1)[len(w.base):]
            before = s1.split("\nbegin\n", 1)[0] + "\nbegin\n" + w.base
            ml_actual = before.count("\n") + 1 + suffix[:suffix.index("REGEN_TIMING_END n2")].count("\n")
            self.assertEqual(recorded, ml_actual)
            self.assertEqual(s0.partition("\nbegin\n")[0].count("\n") + 3, 5)

    def test_oom_classified_as_infrastructure_in_refutation_and_batch(self):
        class OOMChecker:
            def __init__(self, root: Path):
                self.root = root

            def imports(self):
                return ["Main"]

            def _check(self, source, label, **kw):
                p = self.root / f"{label}.thy"
                p.write_text(source)
                log = p.with_suffix(".log")
                log.write_text("Run out of store - interrupting threads\nFailed to recover - exiting\n")
                return {
                    "returncode": 1, "verdict": "undetermined", "failure_class": "resource_exhausted",
                    "source": str(p), "log": str(log), "diagnostic": log.read_text(),
                }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            res = check_refutation(
                OOMChecker(root),
                {"contract_id": "f", "exact_statement": 'lemma f: "False"'},
                "by simp",
                root / "out",
            )
            self.assertEqual(res["status"], "infrastructure_error")
            self.assertTrue(res["framework_blocked"])

    def test_check_batch_queued_timeout_preserves_evidence_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            checker = SimpleNamespace(
                work_dir=Path(tmp), timeout=0.05, native_check_protocol=PROTOCOL,
                imports=lambda: ["Main"], batch_incremental=False,
            )
            pool = NativeResources(slots=1, threads=1, resident_limit=1)
            token = CURRENT_RESOURCES.set(pool)
            try:
                other = SimpleNamespace(work_dir=Path(tmp) / "other", close_prefix=lambda: None)
                with pool.lease(other):
                    old = {"graph": {"nodes": [], "execution_order": [], "revision": 1}, "proofs": {}, "accepted_order": []}
                    ev = proof_batches.check_batch(checker, old, old)
                    self.assertIn("old_binding", ev)
                    self.assertIn("new_binding", ev)
                    self.assertIn("check", ev)
                    self.assertIn("node_results", ev)
                    self.assertTrue(ev["check"]["timed_out"])
            finally:
                CURRENT_RESOURCES.reset(token)

    def test_cold_batch_preserves_protocol_capped_timeout_seconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_graph = {"nodes": [{"id": "n1", "name": "a", "role": "contract", "statement": 'lemma a: "True"', "dependencies": []}],
                         "execution_order": ["n1"], "revision": 1}
            old = {"graph": old_graph, "proofs": {}, "accepted_order": []}
            cand = {"graph": old_graph, "proofs": {"n1": "by simp"}, "accepted_order": ["n1"]}

            class CappedChecker:
                work_dir = root
                timeout = 300
                batch_incremental = False
                batch_candidate_timeout = 600
                native_check_protocol = PROTOCOL

                def imports(self):
                    return ["Main"]

                def _check(self, source, label, timeout=None):
                    p = root / f"{label}.thy"
                    p.write_text(source)
                    log = p.with_suffix(".log")
                    log.write_text("ok\n")
                    return {
                        "verdict": "green", "returncode": 0, "source": str(p), "log": str(log),
                        "timeout_seconds": 300, "total_timeout_seconds": 300, "wall_ms": 1,
                        "native_receipt": {"timeout_seconds": 300, "timeout_scope": None},
                    }

            ev = proof_batches.check_batch(CappedChecker(), old, cand)
            self.assertEqual(ev["check"]["timeout_seconds"], 300)
            self.assertEqual(ev["check"]["native_receipt"]["timeout_seconds"], 300)

    def test_persistent_checker_ml_resolves_locale_exports(self):
        ml = (Path(__file__).parents[2] / "checker" / "persistent_checker.ML").read_text()
        self.assertIn("Facts.dest_static", ml)
        self.assertIn("Long_Name.base_name", ml)

    def test_non_sel4_sessions_use_conditional_l4v_word_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            non_sel4 = IsabelleChecker(
                r / "run", r / "work", l4v_dir=r, semantic_workspace=r, heaps_dir=r,
                base_session="Intervaltree_Project_Base", base_import="Main",
            )
            sel4 = IsabelleChecker(
                r / "run", r / "work2", l4v_dir=r, semantic_workspace=r, heaps_dir=r,
                base_session="Semantic_Base", base_import="Semantic_Base.Semantic_Root",
            )
            g = {"revision": 1, "nodes": [{"id": "n1", "name": "a", "statement": 'lemma a: "True"', "dependencies": []}], "execution_order": ["n1"]}
            s_non = non_sel4._source(g, {"n1": "by simp"}, theory_name="Demo")
            s_sel4 = sel4._source(g, {"n1": "by simp"}, theory_name="Demo")
            self.assertNotIn("\nunbundle l4v_word_context\n", s_non)
            self.assertIn("Bundle.check", s_non)
            self.assertIn("\nunbundle l4v_word_context\n", s_sel4)

            p_non = premise_structure.source(g["nodes"][0], ["Main"], [], "Probe", include_l4v_word_context=False)
            self.assertNotIn("\nunbundle l4v_word_context\n", p_non)
            self.assertIn("Bundle.check", p_non)

    def test_check_executor_marks_token_published_on_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex = CheckExecutor(tmp, workers=1)
            try:
                rec = ex.submit(
                    kind="action", theory="T", binding={}, request={},
                    execute=lambda d: {"ok": True}, inline=True,
                )
                tid = rec["task_id"]
                self.assertTrue(ex.tokens[tid].published)
                self.assertFalse(ex.tokens[tid].cancel())
            finally:
                ex.close()

    def test_check_observation_fallback_does_not_touch_owner_or_deadlock(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            owner = IsabelleChecker(r / "run", r / "owner_work", l4v_dir=r, semantic_workspace=r, heaps_dir=r)
            obs = IsabelleChecker(r / "run", r / "obs_work", l4v_dir=r, semantic_workspace=r, heaps_dir=r)
            obs._observation_owner = owner
            obs._observation_lock = threading.Lock()
            events = []
            owner._batch_worker = SimpleNamespace(
                closed=False, process=SimpleNamespace(poll=lambda: None),
                imports=owner.imports(), close=lambda: events.append("owner_closed"),
            )
            owner._check = lambda *a, **kw: (events.append("owner._check"), {"verdict": "green"})[-1]
            obs._check = lambda *a, **kw: (events.append("obs._check"), {"verdict": "green"})[-1]

            pool = NativeResources(slots=1, threads=1, resident_limit=2)
            token = CURRENT_RESOURCES.set(pool)
            try:
                # Case 1: unsupported mount -> falls back to obs._check directly
                obs._check_observation("theory O imports Main begin end\n", "O", writable_mounts=[(r, "/custom")])
                # Case 2: owner worker dies between check and _try_hot_observation -> no deadlock, falls back to obs._check
                owner._batch_worker.closed = False
                orig_try = owner._try_hot_observation

                def dying_try(*a, **kw):
                    owner._batch_worker.closed = True
                    return orig_try(*a, **kw)

                owner._try_hot_observation = dying_try
                obs._check_observation("theory O imports Main begin end\n", "O")
            finally:
                CURRENT_RESOURCES.reset(token)
            self.assertEqual(events, ["obs._check", "obs._check"])

    def test_heap_quarantine_falls_back_on_exdev(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "src"
            dest = root / "dst"
            receipt = root / "receipts"
            (source / "poly").mkdir(parents=True)
            (dest / "poly").mkdir(parents=True)
            (source / "poly" / "Base").write_bytes(b"GOOD")
            (dest / "poly" / "Base").write_bytes(b"BAD")
            expected = heap_integrity.manifest(source)
            real_link = os.link

            def flaky_link(src, dst, *a, **kw):
                if "damaged-" in str(dst):
                    raise OSError(errno.EXDEV, "Invalid cross-device link")
                return real_link(src, dst, *a, **kw)

            with patch("regen.checker.heap_integrity.os.link", side_effect=flaky_link):
                repairs = heap_integrity.verify_parents(source, dest, expected, receipt_dir=receipt)
            self.assertEqual(len(repairs), 1)
            self.assertEqual((dest / "poly" / "Base").read_bytes(), b"GOOD")
            self.assertEqual(Path(repairs[0]["quarantine"]).read_bytes(), b"BAD")

    def test_hol_and_non_sel4_batch_render_and_validate_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for base_sess in ("HOL", "Intervaltree_Project_Base"):
                with self.subTest(base_session=base_sess):
                    checker = IsabelleChecker(
                        root / f"run-{base_sess}",
                        root / f"work-{base_sess}",
                        l4v_dir=root,
                        semantic_workspace=root,
                        heaps_dir=root,
                        base_session=base_sess,
                        base_import="Main",
                    )
                    checker.batch_incremental = False

                    def fake_check(source_text, label, **kwargs):
                        self.assertNotIn("\nunbundle l4v_word_context\n", source_text)
                        self.assertIn("Bundle.check", source_text)
                        src_file = checker.work_dir / f"{label}.thy"
                        log_file = checker.work_dir / f"{label}.log"
                        src_file.parent.mkdir(parents=True, exist_ok=True)
                        src_file.write_text(source_text, encoding="utf-8")
                        log_file.write_text("OK\n", encoding="utf-8")
                        return {
                            "verdict": "green",
                            "returncode": 0,
                            "diagnostic": "",
                            "source": str(src_file),
                            "log": str(log_file),
                            "wall_ms": 1,
                        }

                    checker._check = fake_check
                    pkg = {
                        "theory": "HolBatch",
                        "file_slot": "HolBatch.thy",
                        "contracts": [{"id": "c1", "name": "t1", "role": "contract", "statement": 'lemma t1: "True"'}],
                    }
                    g0 = proof_batches._standalone_build_graph(pkg, {}, run_id="r1", revision=1)
                    old = {"status": "open", "graph": g0, "proofs": {}, "accepted_order": []}
                    cand = proof_batches.prepare_batch(
                        pkg,
                        old,
                        {
                            "graph": {
                                "generated_nodes": [
                                    {"id": "h1", "name": "h_aux", "role": "helper", "statement": 'lemma h_aux: "True"'}
                                ]
                            },
                            "proofs": {"c1": "by simp"},
                            "reason": "prove c1 with unproved helper declaration",
                        },
                    )
                    # Changed declaration without proving h1 triggers graph_check + candidate check!
                    ev = proof_batches.check_batch(checker, old, cand)
                    self.assertEqual(ev["base_session"], base_sess)
                    self.assertIsNotNone(ev["graph_check"])
                    self.assertEqual(ev["check"]["verdict"], "green")
                    proof_batches.validate_batch_commit(old, cand, ev)


if __name__ == "__main__":
    unittest.main()
