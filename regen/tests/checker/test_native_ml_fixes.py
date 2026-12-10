"""Real local Isabelle2024 end-to-end verification for ML and audit fixes.

Run with:
  REGEN_TEST_ISABELLE=~/verification/isabelle/bin/isabelle \
    python3 -m unittest regen.tests.checker.test_native_ml_fixes -v
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from regen.checker import deferred_audit, premise_structure
from regen.checker.batch_checker import BatchWorker, body
from regen.checker.isabelle_node_checker import (
    IsabelleChecker,
    parse_hex_tsv,
    parse_proof_dependencies,
)
from regen.checker.native_runtime import worker_source
from types import SimpleNamespace


ISABELLE = os.environ.get("REGEN_TEST_ISABELLE")


@unittest.skipUnless(ISABELLE, "set REGEN_TEST_ISABELLE for real local HOL ML tests")
class NativeIsabelleMLFixTests(unittest.TestCase):
    def _run_process_thy(self, root: Path, label: str, source: str, *, timeout: int = 90):
        thy = root / f"{label}.thy"
        thy.write_text(source, encoding="utf-8")
        return subprocess.run(
            [ISABELLE, "process", "-o", "threads=2", "-l", "HOL", "-T", str(thy.with_suffix(""))],
            capture_output=True, text=True, timeout=timeout,
        )

    def _start_local_ml_worker(self, root: Path, ml_file: Path, *, timeout: int = 90):
        raw_ml = worker_source(SimpleNamespace(base_session="HOL"), ml_file.read_text(encoding="utf-8"))
        ml_text = raw_ml.replace('"/worker"', f'"{root}"')
        server = root / "server.ML"
        server.write_text(ml_text, encoding="utf-8")
        log_path = root / "worker.log"
        log_file = log_path.open("w", encoding="utf-8")
        proc = subprocess.Popen(
            [ISABELLE, "process", "-o", "threads=2", "-l", "HOL", "-e", f'ML_file "{server}"'],
            stdout=log_file, stderr=subprocess.STDOUT, text=True,
        )
        return proc, log_file, log_path

    def _wait_file(self, path: Path, proc: subprocess.Popen, log_path: Path, *, timeout: float = 90.0):
        deadline = time.monotonic() + timeout
        while not path.exists():
            if proc.poll() is not None:
                if path.exists():
                    break
                raise AssertionError(f"worker exited early waiting for {path.name}:\n{log_path.read_text()[-4000:]}")
            if time.monotonic() > deadline:
                raise AssertionError(f"timeout waiting for {path.name}:\n{log_path.read_text()[-4000:]}")
            time.sleep(0.05)

    def _send_batch_tx(self, root: Path, proc: subprocess.Popen, log_path: Path,
                       index: int, action: str, text: str = "", *,
                       facts: list[str] = (), line: int = 1, extra: dict[str, str] | None = None):
        stem = str(index)
        (root / f"{stem}.progress_token").write_text(f"tok-{stem}", encoding="utf-8")
        (root / f"{stem}.action").write_text(action, encoding="utf-8")
        (root / f"{stem}.facts").write_text("\n".join(facts), encoding="utf-8")
        (root / f"{stem}.line").write_text(str(line), encoding="utf-8")
        for k, v in (extra or {}).items():
            (root / f"{stem}.{k}").write_text(str(v), encoding="utf-8")
        tmp = root / f"{stem}.tmp"
        tmp.write_text(text, encoding="utf-8")
        tmp.rename(root / f"{stem}.request")
        resp = root / f"{stem}.response"
        self._wait_file(resp, proc, log_path)
        return resp.read_text(encoding="utf-8")

    def test_batch_worker_multiline_checkpoints_restore_and_sketch_soundness(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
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
                'ML \\<open>writeln ("REGEN_TIMING_END n2 " ^ Time.toString (Time.now ()))\\<close>\n'
                'lemma c: "True" by simp\n'
                'ML \\<open>writeln ("REGEN_TIMING_END n3 " ^ Time.toString (Time.now ()))\\<close>\n\n'
                'end\n'
            )
            w_helper = object.__new__(BatchWorker)
            w_helper.root = root
            base0 = body(s0)
            (root / "startup.progress_token").write_text("tok-startup", encoding="utf-8")
            for k, v in [
                ("prefix", base0),
                ("prefix_facts", "a"),
                ("worker_id", "local-test-worker"),
                ("imports", "Main"),
                ("theory_name", "Demo"),
                ("command_timeout", "60"),
                ("candidate_timeout", "60"),
                ("prefix_key", hashlib.sha256(base0.encode()).hexdigest()),
                ("initial_line", str(s0.partition("\nbegin\n")[0].count("\n") + 3)),
            ]:
                (root / k).write_text(v, encoding="utf-8")
            w_helper._write_checkpoints("initial", s0)

            ml_path = Path(__file__).parents[2] / "checker" / "batch_checker.ML"
            proc, log_file, log_path = self._start_local_ml_worker(root, ml_path)
            try:
                self._wait_file(root / "ready", proc, log_path)

                # 1. Incremental check with multi-line proof + 2 checkpoints (n2, n3)
                cps = w_helper._write_checkpoints("1", s1)
                self.assertEqual(len(cps), 3)
                key_n2 = [k for k, v in cps.items() if "REGEN_TIMING_END n2" in v and "REGEN_TIMING_END n3" not in v][0]
                suffix1 = body(s1)[len(base0):]
                before1 = s1.split("\nbegin\n", 1)[0] + "\nbegin\n" + base0
                ans1 = self._send_batch_tx(root, proc, log_path, 1, "check", suffix1,
                                           facts=["b", "c"], line=before1.count("\n") + 1)
                self.assertEqual(ans1, "GREEN", f"check failed: {ans1}\n{log_path.read_text()[-2000:]}")
                captured = set((root / "1.captured_checkpoints").read_text().splitlines())
                self.assertIn(key_n2, captured, "multi-line checkpoint n2 must be captured by ML")

                # 2. Commit batch 1
                self.assertEqual(self._send_batch_tx(root, proc, log_path, 2, "commit"), "COMMITTED")

                # 3. Restore back to checkpoint n2 (rolling back lemma c!)
                ans3 = self._send_batch_tx(root, proc, log_path, 3, "restore",
                                           extra={"checkpoint_key": key_n2})
                self.assertEqual(ans3, "RESTORED", ans3)

                # 4. Confirm lemma b is still available, while rolled-back lemma c is gone!
                (root / "4.checkpoint_keys").write_text("", encoding="utf-8")
                (root / "4.checkpoint_lines").write_text("", encoding="utf-8")
                ans4 = self._send_batch_tx(root, proc, log_path, 4, "check",
                                           'lemma c2: "True" by (rule b)\n', facts=["c2"], line=20)
                self.assertEqual(ans4, "GREEN", ans4)

                (root / "5.checkpoint_keys").write_text("", encoding="utf-8")
                (root / "5.checkpoint_lines").write_text("", encoding="utf-8")
                ans5 = self._send_batch_tx(root, proc, log_path, 5, "check",
                                           'lemma uses_rolled_back: "True" by (rule c)\n',
                                           facts=["uses_rolled_back"], line=20)
                self.assertTrue(ans5.startswith("RED\n"), f"rolled-back fact c should not exist: {ans5}")

                # 5. Sketch soundness checks (BUG-02)
                # 5a. Valid sketch: helper h1 uses sorry, target uses h1
                ans6 = self._send_batch_tx(
                    root, proc, log_path, 6, "sketch",
                    'lemma h1: "False" sorry\nlemma target: "False" by (rule h1)\n',
                    facts=["h1"], line=20,
                )
                self.assertEqual(ans6, "CONDITIONAL", ans6)

                # 5b. Stolen sorry: h1 proved normally, target uses sorry -> MUST BE RED
                ans7 = self._send_batch_tx(
                    root, proc, log_path, 7, "sketch",
                    'lemma h1: "True" by simp\nlemma target: "False" sorry\n',
                    facts=["h1"], line=20,
                )
                self.assertTrue(ans7.startswith("RED\n"), f"stolen sorry must fail: {ans7}")
                self.assertIn("did not match an expected sketch helper", ans7)

                # 5c. Internal subgoal sorry inside proof -> MUST BE RED
                ans8 = self._send_batch_tx(
                    root, proc, log_path, 8, "sketch",
                    'lemma target: "False"\nproof -\n  have h1: "False" sorry\n  then show ?thesis by simp\nqed\n',
                    facts=["h1"], line=20,
                )
                self.assertTrue(ans8.startswith("RED\n"), f"subgoal sorry must fail: {ans8}")

                # 5d. oops bypass -> MUST BE RED
                ans9 = self._send_batch_tx(
                    root, proc, log_path, 9, "sketch",
                    'lemma target: "False" oops\n', facts=[], line=20,
                )
                self.assertTrue(ans9.startswith("RED\n"), f"oops must fail: {ans9}")
                self.assertIn('Forbidden command in candidate: "oops"', ans9)

                # 5e. declaration command in candidate -> MUST BE RED
                ans10 = self._send_batch_tx(
                    root, proc, log_path, 10, "sketch",
                    'lemma target: "True" by simp\ndeclaration \\<open>fn _ => I\\<close>\n',
                    facts=[], line=20,
                )
                self.assertTrue(ans10.startswith("RED\n"), f"declaration must fail: {ans10}")
                self.assertIn('Forbidden command in candidate: "declaration"', ans10)
            finally:
                (root / "stop").touch()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                log_file.close()

    def test_persistent_checker_ml_resolves_named_locale_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prefix = 'locale my_loc = fixes n :: nat assumes h: "n = 0"\n'
            for k, v in [
                ("command_timeout", "60"),
                ("prefix", prefix),
                ("imports", "Main"),
                ("theory_name", "LocDemo"),
                ("fact_name", "loc_thm"),
                ("line_number", "10"),
            ]:
                (root / k).write_text(v, encoding="utf-8")
            ml_path = Path(__file__).parents[2] / "checker" / "persistent_checker.ML"
            proc, log_file, log_path = self._start_local_ml_worker(root, ml_path)
            try:
                self._wait_file(root / "ready", proc, log_path)
                req = 'context my_loc begin\nlemma loc_thm: "n = 0" by (rule h)\nend\n'
                (root / "1.tmp").write_text(req, encoding="utf-8")
                (root / "1.tmp").rename(root / "1.request")
                resp = root / "1.response"
                self._wait_file(resp, proc, log_path)
                self.assertEqual(resp.read_text(encoding="utf-8"), "GREEN")
            finally:
                (root / "stop").touch()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                log_file.close()

    def test_complete_audit_immediate_deferred_axiom_check_and_premise_structure_on_hol(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audit_dir = root / "audit"
            audit_dir.mkdir()
            checker = IsabelleChecker(
                root / "run", root / "work",
                l4v_dir=root, semantic_workspace=root, heaps_dir=root,
                base_session="Intervaltree_Project_Base", base_import="Main",
            )
            graph = {
                "theory": "HolAudit",
                "file_slot": "HolAudit.thy",
                "revision": 1,
                "nodes": [
                    {"id": "n1", "name": "t1", "role": "contract", "statement": 'lemma t1: "True"', "dependencies": []},
                ],
                "execution_order": ["n1"],
            }
            proofs = {"n1": "by simp"}

            # 1. Both immediate and deferred audit pass on vanilla HOL (BUG-04 & BUG-10)
            for pol in (deferred_audit.LEGACY, deferred_audit.DEFERRED):
                with self.subTest(audit_policy=pol):
                    for f in audit_dir.iterdir():
                        f.unlink()
                    checker.audit_policy = pol
                    src = checker.complete_audit_source(graph, proofs, theory_name=f"Audit_{pol.replace('-', '_')}")
                    src = src.replace('"/audit-output/', f'"{audit_dir}/')
                    res = self._run_process_thy(root, f"Audit_{pol.replace('-', '_')}", src)
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    tsvs = list(audit_dir.glob("proof-dependencies-*.tsv"))
                    self.assertEqual(len(tsvs), 1)
                    parsed = parse_proof_dependencies(tsvs[0], node_id="n1")
                    self.assertFalse(parsed["has_skip_proof"])
                    self.assertEqual(parsed["oracle_count"], 0)
                    if pol == deferred_audit.DEFERRED:
                        self.assertIn("DEFERRED_AUDIT_COMPLETE", res.stdout)

            # 2. Axiom injection must be caught by regen_audit_baseline_axioms
            checker.audit_policy = deferred_audit.LEGACY
            src_ax = checker.complete_audit_source(graph, proofs, theory_name="Audit_Axiom")
            src_ax = src_ax.replace('"/audit-output/', f'"{audit_dir}/')
            src_ax = src_ax.replace('lemma t1: "True"', 'axiomatization bad_ax :: bool where bad_ax_ax: "bad_ax"\nlemma t1: "True"')
            res_ax = self._run_process_thy(root, "Audit_Axiom", src_ax)
            self.assertNotEqual(res_ax.returncode, 0)
            self.assertIn("Audit theory introduced new axioms", res_ax.stdout + res_ax.stderr)

            # 3. premise_structure on vanilla HOL (BUG-10)
            sym_dir = root / "sym"
            sym_dir.mkdir()
            p_src = premise_structure.source(
                graph["nodes"][0], ["Main"],
                [{"record_id": "r1", "canonical_name": "HOL.TrueI"}],
                "Premise_Hol", include_l4v_word_context=False,
            ).replace('"/symbol-output/', f'"{sym_dir}/')
            res_p = self._run_process_thy(root, "Premise_Hol", p_src)
            self.assertEqual(res_p.returncode, 0, res_p.stdout + res_p.stderr)
            rows = parse_hex_tsv(sym_dir / "structure.tsv")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][1][0], "r1")
            self.assertEqual(rows[0][1][1], "conclusion_match")


if __name__ == "__main__":
    unittest.main()
