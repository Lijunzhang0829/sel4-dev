#!/usr/bin/env python3
"""End-to-end demonstration of the regen/checker Isabelle 2024 runtime.

Runs directly against a local Isabelle 2024 installation (no Docker required)
using the real BatchWorker Python + Isabelle/ML stack (batch_checker.py,
batch_checker.ML, batch_audit.py, proof_batches.py).

Usage:
  python3 -m regen.demo_checker
  python3 -m regen.demo_checker --isabelle ~/verification/isabelle/bin/isabelle
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import uuid

from regen.checker.batch_checker import BatchWorker, body
from regen.checker.native_runtime import worker_source
from regen.checker.proof_batches import _safe_text


THEORY_HEADER = 'theory Demo_Incremental\n  imports\n    "Main"\nbegin\n\n'


def render_theory(blocks: list[str]) -> str:
    return THEORY_HEADER + "\n".join(blocks) + "\n\nend\n"


def timing_end(node_id: str) -> str:
    return f'ML \\<open>writeln ("REGEN_TIMING_END {node_id} " ^ Time.toString (Time.now ()))\\<close>'


class LocalBatchWorker(BatchWorker):
    """BatchWorker transport running directly on a local Isabelle process.

    Reuses 100% of BatchWorker's protocol, checkpointing, audit validation,
    sketch enforcement, and batch_checker.ML without requiring Docker.
    """

    def __init__(self, isabelle_bin: Path, work_dir: Path, source: str, names: list[str], imports: list[str]):
        self.checker = SimpleNamespace(
            work_dir=work_dir,
            timeout=90,
            batch_candidate_timeout=60,
            base_session="HOL",
            base_import="Main",
            image="local-isabelle2024",
            architecture="X64",
            previous_theories=[],
            imports=lambda: list(imports),
        )
        self.closed = False
        self.index = 0
        self.name = "regen-demo-" + uuid.uuid4().hex[:12]
        self.root = work_dir / self.name
        self.root.mkdir(parents=True)
        self._progress_tokens = {"startup": uuid.uuid4().hex}
        (self.root / "startup.progress_token").write_text(self._progress_tokens["startup"], encoding="utf-8")
        self.base = body(source)
        self.pending = None
        self.imports = list(imports)
        self.prefix_timeout = 90
        self.label = source.splitlines()[0].split()[1]
        for key, value in [
            ("prefix", self.base),
            ("prefix_facts", "\n".join(names)),
            ("worker_id", self.name),
            ("imports", "\n".join(imports)),
            ("theory_name", self.label),
            ("command_timeout", "60"),
            ("prefix_timeout", "90"),
            ("candidate_timeout", "60"),
        ]:
            (self.root / key).write_text(value, encoding="utf-8")
        self.checkpoints = self._write_checkpoints("initial", source)
        self.checkpoints[hashlib.sha256(self.base.encode()).hexdigest()] = self.base
        (self.root / "prefix_key").write_text(hashlib.sha256(self.base.encode()).hexdigest(), encoding="utf-8")
        (self.root / "initial_line").write_text(
            str(source.partition("\nbegin\n")[0].count("\n") + 3), encoding="utf-8"
        )
        ml_source = worker_source(
            self.checker,
            (Path(__file__).parent / "checker" / "batch_checker.ML").read_text(encoding="utf-8"),
        ).replace('"/worker"', f'"{self.root}"')
        server_ml = self.root / "server.ML"
        server_ml.write_text(ml_source, encoding="utf-8")
        self.log = (self.root / "worker.log").open("w", encoding="utf-8")
        self.process = subprocess.Popen(
            [str(isabelle_bin), "process", "-o", "threads=2", "-l", "HOL", "-e", f'ML_file "{server_ml}"'],
            stdout=self.log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.wait(self.root / "ready")

    def close(self):
        if self.closed:
            return
        try:
            (self.root / "stop").touch()
        except OSError:
            pass
        if self.process.poll() is None:
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
        try:
            self.log.close()
        finally:
            self.closed = True


def section(title: str) -> None:
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


def report(label: str, passed: bool, detail: str) -> None:
    status = "PASS" if passed else "FAIL"
    print(f"  [{status}] {label}: {detail}")
    if not passed:
        raise AssertionError(f"Demo assertion failed: {label}: {detail}")


def run_demo(isabelle_bin: Path) -> None:
    if not isabelle_bin.is_file():
        raise FileNotFoundError(f"Isabelle executable not found: {isabelle_bin}")

    with tempfile.TemporaryDirectory(prefix="regen-checker-demo-") as tmp:
        work_dir = Path(tmp)
        print(f"Isabelle binary : {isabelle_bin}")
        print(f"Working dir     : {work_dir}")

        # ------------------------------------------------------------------
        # Scenario 1: Incremental growth, rejection/recovery, theorem reuse,
        #             and historical checkpoint rollback.
        # ------------------------------------------------------------------
        section("Scenario 1: Incremental Build, Rejection/Recovery, Reuse & Rollback")

        block_base = [
            'lemma base_imp: "P \\<longrightarrow> P"\n  by (rule impI)',
            timing_end("n0_base"),
        ]
        src_v0 = render_theory(block_base)
        t0 = time.monotonic()
        worker = LocalBatchWorker(isabelle_bin, work_dir, src_v0, ["base_imp"], ["Main"])
        startup_ms = round((time.monotonic() - t0) * 1000)
        report("1.1 Resident worker startup & initial prefix audit", True, f"ready in {startup_ms} ms")

        try:
            # 1.2 Append multi-line proof + theorem referencing base_imp
            block_step1 = [
                *block_base,
                'lemma step1_conj: "A \\<longrightarrow> B \\<longrightarrow> (A \\<and> B)"\n'
                'proof (rule impI)\n'
                '  assume a: "A"\n'
                '  show "B \\<longrightarrow> (A \\<and> B)"\n'
                '  proof (rule impI)\n'
                '    assume b: "B"\n'
                '    from a b show "A \\<and> B" by (rule conjI)\n'
                '  qed\n'
                'qed',
                timing_end("n1_conj"),
                'lemma step1_uses_base: "Q \\<longrightarrow> Q"\n  by (rule base_imp)',
                timing_end("n1_uses_base"),
            ]
            src_v1 = render_theory(block_step1)
            res_v1 = worker.check_batch(src_v1, ["step1_conj", "step1_uses_base"])
            report(
                "1.2 Incremental batch #1 (reuses base_imp + multi-line proof)",
                res_v1["verdict"] == "green" and "audit_sha256" in res_v1,
                f"verdict={res_v1['verdict']}, wall={res_v1['wall_ms']} ms, audit={res_v1['audit_sha256'][:12]}...",
            )
            worker.align(body(src_v1))
            report("1.2b Commit batch #1 into base", worker.base == body(src_v1), "COMMITTED")

            # 1.3 Submit a failing proof -> rejected, base remains intact
            block_bad = [
                *block_step1,
                'lemma bad_claim: "P \\<longrightarrow> Q"\n  by (rule base_imp)',
                timing_end("n_bad"),
            ]
            res_bad = worker.check_batch(render_theory(block_bad), ["bad_claim"])
            reuse_diag = (res_bad.get("native_proof_state_full") or {}).get("reuse_diagnostics", {})
            report(
                "1.3 Failing proof rejected & state preserved",
                res_bad["verdict"] == "red" and worker.pending is None and worker.base == body(src_v1),
                f"verdict={res_bad['verdict']}, wall={res_bad['wall_ms']} ms, "
                f"rule_diag={reuse_diag.get('matching', {}).get('status')}",
            )

            # 1.4 Follow-up valid proof reuses BOTH step1_conj and step1_uses_base
            block_step2 = [
                *block_step1,
                'lemma step2_chain: "A \\<longrightarrow> B \\<longrightarrow> (A \\<and> B)"\n'
                '  by (rule step1_conj)',
                timing_end("n2_chain"),
                'lemma step2_extra: "True"\n  by (rule TrueI)',
                timing_end("n2_extra"),
            ]
            src_v2 = render_theory(block_step2)
            res_v2 = worker.check_batch(src_v2, ["step2_chain", "step2_extra"])
            report(
                "1.4 Incremental batch #2 after rejection (reuses step1_conj)",
                res_v2["verdict"] == "green",
                f"verdict={res_v2['verdict']}, wall={res_v2['wall_ms']} ms",
            )
            worker.align(body(src_v2))

            # 1.5 Roll back to checkpoint after step2_chain (undoing step2_extra)
            prefix_at_chain = body(render_theory(block_step2[:-2]))
            report(
                "1.5a Checkpoint after n2_chain captured & alignable",
                worker.can_align(prefix_at_chain),
                f"checkpoints_tracked={len(worker.checkpoints)}",
            )
            worker.align(prefix_at_chain)
            report(
                "1.5b Restore to n2_chain checkpoint",
                worker.base == prefix_at_chain,
                "RESTORED (step2_extra undone, step2_chain retained)",
            )

            # Confirm step2_chain still works while step2_extra is gone
            src_uses_kept = render_theory([
                *block_step2[:-2],
                'lemma after_restore_ok: "A \\<longrightarrow> B \\<longrightarrow> (A \\<and> B)"\n'
                '  by (rule step2_chain)',
                timing_end("n2_after_ok"),
            ])
            res_kept = worker.check_batch(src_uses_kept, ["after_restore_ok"])
            report(
                "1.5c Post-restore proof referencing retained theorem step2_chain",
                res_kept["verdict"] == "green",
                f"verdict={res_kept['verdict']}, wall={res_kept['wall_ms']} ms",
            )

            src_uses_undone = render_theory([
                *block_step2[:-2],
                'lemma after_restore_gone: "True"\n  by (rule step2_extra)',
                timing_end("n2_after_gone"),
            ])
            res_gone = worker.check_batch(src_uses_undone, ["after_restore_gone"])
            report(
                "1.5d Post-restore proof referencing rolled-back step2_extra fails",
                res_gone["verdict"] == "red",
                f"verdict={res_gone['verdict']} (confirms theory state truly rolled back)",
            )

            # ------------------------------------------------------------------
            # Scenario 2: Sketch handling & sorry enforcement
            # ------------------------------------------------------------------
            section("Scenario 2: Conditional Sketch & Zero-Sorry Final Guarantee")

            base_blocks = block_step2[:-2]
            # 2.1 Valid sketch with 2 admitted helpers + consumer theorem
            sketch_valid = render_theory([
                *base_blocks,
                'lemma h_a: "A" sorry',
                'lemma h_b: "B" sorry',
                'lemma sketch_goal: "A \\<and> B"\n  by (rule conjI[OF h_a h_b])',
            ])
            res_sk_ok = worker.check_sketch(sketch_valid, ["h_a", "h_b"])
            report(
                "2.1 Valid sketch with exact admitted helpers [h_a, h_b]",
                res_sk_ok["verdict"] == "green" and res_sk_ok["publishable"] is False,
                f"verdict={res_sk_ok['verdict']} (CONDITIONAL), publishable={res_sk_ok['publishable']}, "
                f"wall={res_sk_ok['wall_ms']} ms",
            )

            # 2.2 Sketch state is discarded: referencing h_a in normal check fails
            src_leak = render_theory([
                *base_blocks,
                'lemma leak_check: "A"\n  by (rule h_a)',
                timing_end("n_leak"),
            ])
            res_leak = worker.check_batch(src_leak, ["leak_check"])
            report(
                "2.2 Sketch admitted helpers do NOT leak into committed base",
                res_leak["verdict"] == "red",
                f"verdict={res_leak['verdict']} (h_a was discarded)",
            )

            # 2.3 Stolen sorry: helper proved normally, consumer uses sorry -> RED
            sketch_stolen = render_theory([
                *base_blocks,
                'lemma h_a: "True" by (rule TrueI)',
                'lemma sketch_goal: "False" sorry',
            ])
            res_stolen = worker.check_sketch(sketch_stolen, ["h_a"])
            report(
                "2.3 Stolen sorry quota (consumer uses sorry instead of h_a) rejected",
                res_stolen["verdict"] == "red" and "did not match an expected sketch helper" in res_stolen["diagnostic"],
                res_stolen["diagnostic"].splitlines()[-1],
            )

            # 2.4 Internal subgoal sorry inside Isar proof -> RED
            sketch_subgoal = render_theory([
                *base_blocks,
                'lemma sketch_goal: "False"\nproof -\n  have h_a: "False" sorry\n  then show ?thesis by assumption\nqed',
            ])
            res_sub = worker.check_sketch(sketch_subgoal, ["h_a"])
            report(
                "2.4 Subgoal sorry inside proof body rejected",
                res_sub["verdict"] == "red" and "top-level sketch helper" in res_sub["diagnostic"],
                res_sub["diagnostic"].splitlines()[-1],
            )

            # 2.5 oops in sketch -> blocked before ML execution
            sketch_oops = render_theory([
                *base_blocks,
                'lemma sketch_goal: "False" oops',
            ])
            oops_blocked = False
            try:
                worker.check_sketch(sketch_oops, [])
            except ValueError as err:
                oops_blocked = "unsafe command" in str(err)
            report("2.5 oops bypass in sketch blocked", oops_blocked, "ValueError('sketch contains an unsafe command')")

            # 2.6 Final commit: sorry is forbidden in check_batch; resolving all helpers passes!
            src_final_with_sorry = render_theory([
                *base_blocks,
                'lemma final_goal: "True \\<and> True" sorry',
                timing_end("n_final_bad"),
            ])
            res_final_sorry = worker.check_batch(src_final_with_sorry, ["final_goal"])
            report(
                "2.6a Final check_batch rejects any unresolved sorry",
                res_final_sorry["verdict"] == "red",
                res_final_sorry["diagnostic"].splitlines()[-1],
            )

            src_final_clean = render_theory([
                *base_blocks,
                'lemma helper_true_1: "True" by (rule TrueI)',
                timing_end("n_h1"),
                'lemma helper_true_2: "True" by (rule TrueI)',
                timing_end("n_h2"),
                'lemma final_goal: "True \\<and> True"\n  by (rule conjI[OF helper_true_1 helper_true_2])',
                timing_end("n_final_ok"),
            ])
            res_final_ok = worker.check_batch(src_final_clean, ["helper_true_1", "helper_true_2", "final_goal"])
            report(
                "2.6b Final check_batch passes once all helpers are genuinely proved",
                res_final_ok["verdict"] == "green" and "audit_sha256" in res_final_ok,
                f"verdict={res_final_ok['verdict']}, audited_facts={res_final_ok['audited_facts']}",
            )
            worker.align(body(src_final_clean))

            # ------------------------------------------------------------------
            # Scenario 3: Robustness against rich Isabelle syntax & adversarial inputs
            # ------------------------------------------------------------------
            section("Scenario 3: Isabelle Syntax & Adversarial Input Robustness")

            # 3.1 Rich valid Isabelle syntax: nested comments, cartouches, Isabelle
            #     symbols, structured Isar fixes/assumes/shows, named locale export
            rich_proof = (
                '(* outer (* nested comment mentioning sorry ML declaration *) comment *)\n'
                'proof -\n'
                '  have step_a: \\<open>A \\<and> B\\<close> if p: \\<open>A\\<close> and q: \\<open>B\\<close> for A B\n'
                '    by (rule conjI[OF p q])\n'
                '  show ?thesis\n'
                '  proof (rule impI)\n'
                '    assume pq: \\<open>P \\<and> Q\\<close>\n'
                '    have p: "P" by (rule conjunct1[OF pq])\n'
                '    have q: "Q" by (rule conjunct2[OF pq])\n'
                '    show \\<open>Q \\<and> P\\<close> by (rule step_a[OF q p])\n'
                '  qed\n'
                'qed'
            )
            _safe_text(rich_proof)
            base_after_final = [
                *base_blocks,
                'lemma helper_true_1: "True" by (rule TrueI)',
                timing_end("n_h1"),
                'lemma helper_true_2: "True" by (rule TrueI)',
                timing_end("n_h2"),
                'lemma final_goal: "True \\<and> True"\n  by (rule conjI[OF helper_true_1 helper_true_2])',
                timing_end("n_final_ok"),
            ]
            src_rich = render_theory([
                *base_after_final,
                'lemma rich_syntax: "(P \\<and> Q) \\<longrightarrow> (Q \\<and> P)"\n' + rich_proof,
                timing_end("n_rich"),
                'context preorder begin\n'
                'lemma loc_export: "less_eq x x"\n'
                '  by (rule order_refl)\n'
                'end',
                timing_end("n_locale"),
            ])
            res_rich = worker.check_batch(src_rich, ["rich_syntax", "loc_export"])
            report(
                "3.1 Rich Isabelle syntax (nested comments, cartouches, Isabelle symbols, named locale)",
                res_rich["verdict"] == "green",
                f"verdict={res_rich['verdict']}, wall={res_rich['wall_ms']} ms, audited={res_rich['audited_facts']}"
                + (f", diag={res_rich['diagnostic']}" if res_rich["verdict"] != "green" else ""),
            )
            worker.align(body(src_rich))

            # 3.2 Adversarial static filter inputs
            adversarial_cases = [
                ("cartouche-quote ML_prf bypass",
                 '\\<comment> \\<open>"\\<close>\nML_prf \\<open>OS.Process.exit OS.Process.success\\<close>\n\\<comment> \\<open>"\\<close>'),
                ("Unicode cartouche bypass", '‹"›\nML \\<open>1\\<close>\n‹"›'),
                ("verbatim {*...*} bypass", '{*"*}\nML \\<open>1\\<close>\n{*"*}'),
                ("backtick bypass", '`"`\nsorry\n`"`'),
                ("declaration ML command", 'by (rule TrueI)\ndeclaration \\<open>fn _ => I\\<close>'),
                ("raw_tactic method", 'by (raw_tactic \\<open>all_tac\\<close>)'),
                ("unclosed cartouche", 'have \\<open>P = P'),
            ]
            blocked_count = 0
            for name, payload in adversarial_cases:
                try:
                    _safe_text(payload)
                except ValueError:
                    blocked_count += 1
                else:
                    report(f"3.2 Adversarial input ({name})", False, "was NOT blocked!")
            report(
                "3.2 All adversarial syntax bypasses rejected by _safe_text",
                blocked_count == len(adversarial_cases),
                f"{blocked_count}/{len(adversarial_cases)} payloads blocked",
            )

            # 3.3 Defense-in-depth: ML kernel independently blocks declaration even if sent directly
            src_ml_defense = render_theory([
                *base_after_final,
                'lemma rich_syntax: "(P \\<and> Q) \\<longrightarrow> (Q \\<and> P)"\n' + rich_proof,
                timing_end("n_rich"),
                'context preorder begin\n'
                'lemma loc_export: "less_eq x x"\n'
                '  by (rule order_refl)\n'
                'end',
                timing_end("n_locale"),
                'lemma sneak: "True" by (rule TrueI)\ndeclaration \\<open>fn _ => I\\<close>',
                timing_end("n_sneak"),
            ])
            res_ml_def = worker.check_batch(src_ml_defense, ["sneak"])
            report(
                "3.3 ML-side defense-in-depth blocks forbidden command 'declaration'",
                res_ml_def["verdict"] == "red" and 'Forbidden command in candidate: "declaration"' in res_ml_def["diagnostic"],
                res_ml_def["diagnostic"].splitlines()[-1],
            )

        finally:
            worker.close()

    print(f"\n{'=' * 72}\nALL DEMO CHECKS PASSED SUCCESSFULLY!\n{'=' * 72}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run real Isabelle 2024 checker demo.")
    default_isa = os.environ.get("REGEN_TEST_ISABELLE", os.path.expanduser("~/verification/isabelle/bin/isabelle"))
    parser.add_argument("--isabelle", default=default_isa, help="Path to local isabelle executable")
    args = parser.parse_args()
    run_demo(Path(args.isabelle).expanduser())
    return 0


if __name__ == "__main__":
    sys.exit(main())
