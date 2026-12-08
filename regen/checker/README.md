# `regen/checker` — Standalone Agent-Native Isabelle Checker Runtime

This package provides a non-invasive, transactional Isabelle/HOL checking and
introspection runtime built purely on stock Isabelle2024 / Isabelle2026 via
Isabelle/ML (`isabelle process`, `ML`, `ML_val`) without modifying Isabelle
source code or Docker images.

## Generalized Checker Primitives

1. **Transactional Multi-Action Persistent Worker** (`batch_checker.ML`,
   `batch_checker.py`, `batch_audit.py`, `persistent_checker.ML/.py`):
   Maintains an immutable `Toplevel.state` prefix (`base`) and declaration-boundary
   `checkpoints` inside a resident Poly/ML container, supporting five isolated
   actions: `check`, `commit`, `restore`, `sketch` (exact harness-counted
   temporary admissions, immediately discarded), and `observe` (isolated read-only
   theory from parent imports).
2. **Context Amortization & Deferred Kernel Audit** (`checker_policy.py`,
   `deferred_audit.py`, `native_fact_audit.py`, `declaration_cache.py`,
   `isabelle_node_checker.py`):
   `arch-reuse-v1` merges adjacent plain lemmas under a shared locale
   interpretation while preserving dependency equivalence via
   `Proof_Context.transfer_facts`; `declaration-export-deferred-v2` binds unique
   exported facts at declaration boundaries and defers `Thm.consolidate` /
   `Thm_Deps` to theory end so Isabelle's internal future-proof parallelism stays
   unblocked.
3. **Bounded Read-Only Kernel Introspection** (`premise_structure.py`,
   `native_reuse_diagnostics.ML/.py`, `observation_outputs.py`):
   Performs kernel-level `Pattern.match` / `Sign.typ_match` premise reranking
   with instantiated remaining subgoals and ≤0.5s `Method.rule_tac` failure
   diagnostics without altering authoritative verdicts.
4. **Context-Relative Certified Refutation** (`contract_refutation*.ML`,
   `contract_refutation.py`, `result_scope.py`):
   Separates outer locale/environment assumptions $E$ from target assumptions $A$
   at the `Expression.read_statement` boundary to verify
   $E \Longrightarrow \neg(\forall x.\ A\ x \longrightarrow Q\ x)$ with zero
   `skip_proof` / oracle / new-axiom dependencies.
5. **Atomic Audit Receipts & Replayable Certificates** (`seal_evidence.py`,
   `legacy_seal_audit.py`, `native_check_receipt.py`, `proof_batches.py`):
   Static command safety gate, atomic `.audit.xml` → `.response` publication,
   isolated child-session sealing, and self-contained offline-replayable seal
   certificates (v3 full and v4 partial positive exports).
6. **Process Lease, Heap Integrity & Fault-Domain Isolation** (`check_executor.py`,
   `check_tasks.py`, `check_protocol.py`, `native_container.py`,
   `native_runtime.py`, `native_progress.py`, `worker_owner.sh`,
   `heap_integrity.py`):
   PID-1 container heartbeat dead-man switch, bounded resource/resident LRU
   pooling with optional cross-process `flock` slots, Poly/ML heap integrity
   quarantine/repair, and strict separation of proof timeouts from
   infrastructure/watchdog errors.

## Running Unit Tests

```bash
python3 -m unittest discover -s regen/tests/checker -v
```
