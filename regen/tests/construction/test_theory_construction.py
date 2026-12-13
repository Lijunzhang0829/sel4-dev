"""Acceptance and unit tests for Module 02 · Theory Construction (regen/construction).

Covers C1, C2, C3, C4, C5a, C5b, M-Race, P-1Slot, and P-2Slots (both deterministic
concurrency barriers and live multi-container Isabelle/HOL verification).
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET

from regen.checker._runtime_io import freeze_evidence
from regen.checker.isabelle_node_checker import IsabelleChecker
from regen.construction.workspace import (
    MigrationRejectedError,
    NativeCheckerPool,
    ReservedByPendingCheckError,
    StaleLeaseError,
    StaleOwnershipError,
    TheoryWorkspace,
    migrate_unstarted_spec,
)

LIVE_ISABELLE_DIR = Path('/home/lijun/seL4-docker-main/verification/isabelle')
LIVE_HEAPS_DIR = Path(
    '/home/lijun/seL4-docker-main/.worktrees/semantic-base-repository-planning/'
    'reports/regen/refine-planning-input-current/checker-assets/heaps'
)


def _build_v4_audit_xml(*, worker_id, request_id, theory_label, prefix, delta,
                        imports, target_deps):
    """Build valid audited-batch-worker-v4 XML for deterministic unit tests."""
    root = ET.Element('batch_audit', {
        'version': '4',
        'worker': worker_id,
        'request': str(request_id),
        'theory': theory_label,
    })
    ET.SubElement(root, 'prefix').text = prefix
    ET.SubElement(root, 'delta').text = delta
    imp_el = ET.SubElement(root, 'imports')
    for imp in imports:
        ET.SubElement(imp_el, 'import').text = imp
    facts_el = ET.SubElement(root, 'facts')
    deps_el = ET.SubElement(root, 'dependencies')
    sigs_el = ET.SubElement(root, 'signatures')
    for name, deps in target_deps:
        ET.SubElement(facts_el, 'fact').text = name
        exported = f'{theory_label}.{name}'
        t_el = ET.SubElement(deps_el, 'target', {
            'name': name,
            'exported': exported,
        })
        for cname, fidx in deps:
            ET.SubElement(t_el, 'dep', {
                'canonical_name': cname,
                'fact_index': str(fidx),
            })
        s_el = ET.SubElement(sigs_el, 'target', {
            'name': name,
            'exported': exported,
        })
        digest_hex = hashlib.sha1(f'{exported}:{delta}'.encode('utf-8')).hexdigest()
        thm_el = ET.SubElement(s_el, 'thm', {
            'index': '0',
            'prop_digest': 'isabelle-term-yxml-sha1:' + digest_hex,
            'concl_head': 'HOL.True',
            'prem_count': '0',
        })
        ET.SubElement(thm_el, 'const', {'name': 'HOL.True'})
        ET.SubElement(thm_el, 'type', {'name': 'HOL.bool'})
    return ET.tostring(root, encoding='unicode')


class _ControlledMockWorker:
    """Simulates BatchWorker v3 faithfully with programmable proof verdicts & concurrency gates."""

    def __init__(self, checker, source, names, imports, controller):
        self.checker = checker
        self.closed = False
        self.index = 0
        self.name = 'regen-batch-mock-' + checker.theory_id
        self.imports = list(imports)
        self.base = source.split('\nbegin\n', 1)[1].rsplit('\nend\n', 1)[0]
        self.pending = None
        self.label = source.splitlines()[0].split()[1]
        self.checkpoints = {hashlib.sha256(self.base.encode()).hexdigest(): self.base}
        self._ctrl = controller

        class _Proc:
            @staticmethod
            def poll():
                return None

        self.process = _Proc()

    def close(self):
        self.closed = True

    def can_align(self, prefix):
        return (
            prefix in (self.base, self.pending)
            or hashlib.sha256(prefix.encode()).hexdigest() in self.checkpoints
        )

    def align(self, prefix):
        if prefix == self.base:
            return
        if prefix == self.pending:
            self.base = prefix
            self.pending = None
            return
        key = hashlib.sha256(prefix.encode()).hexdigest()
        if self.checkpoints.get(key) != prefix:
            raise ValueError('mock worker prefix mismatch')
        self.base = prefix
        self.pending = None

    def check_batch(self, source, names):
        self.index += 1
        candidate = source.split('\nbegin\n', 1)[1].rsplit('\nend\n', 1)[0]
        suffix = candidate[len(self.base):]
        gate = self._ctrl.gates.get(names[0]) if names else None
        if gate is not None:
            entered, release = gate
            entered.set()
            release.wait(timeout=15)

        verdict, deps_by_name, diag = self._ctrl.evaluate(self.label, self.base, suffix, names)
        src_path = self.checker.work_dir / f'{self.index}.thy'
        log_path = self.checker.work_dir / f'{self.index}.log'
        src_path.parent.mkdir(parents=True, exist_ok=True)
        src_path.write_text(source, encoding='utf-8')
        log_path.write_text(diag + '\n', encoding='utf-8')

        if verdict != 'green':
            self.pending = None
            return freeze_evidence({
                'verdict': 'red',
                'returncode': 1,
                'diagnostic': diag,
                'timed_out': False,
                'timeout_scope': None,
                'timeout_seconds': 30,
                'source': str(src_path),
                'log': str(log_path),
                'wall_ms': 5,
                'check_scope': 'committed-prefix-and-incremental-batch',
                'incremental': 'audited-batch-worker-v3',
                'prefix_sha256': hashlib.sha256(self.base.encode()).hexdigest(),
                'delta_sha256': hashlib.sha256(suffix.encode()).hexdigest(),
                'audited_facts': list(names),
                'worker': self.name,
            })

        target_deps = [(n, deps_by_name.get(n, [])) for n in names]
        xml_str = _build_v4_audit_xml(
            worker_id=self.name,
            request_id=self.index,
            theory_label=self.label,
            prefix=self.base,
            delta=suffix,
            imports=self.imports,
            target_deps=target_deps,
        )
        from regen.checker.batch_audit import PROTOCOL, validate_native_audit
        audit = {
            'audit_content': xml_str,
            'audit_sha256': hashlib.sha256(xml_str.encode()).hexdigest(),
            'request_id': self.index,
            'worker': self.name,
        }
        parsed = validate_native_audit(
            audit, prefix=self.base, delta=suffix, names=names,
            imports=self.imports, label=self.label, expected_version='4',
        )
        self.pending = candidate
        self.checkpoints[hashlib.sha256(candidate.encode()).hexdigest()] = candidate
        return freeze_evidence({
            **audit,
            'dependency_status': parsed['dependency_status'],
            'signature_status': parsed['signature_status'],
            'fact_dependencies': parsed['fact_dependencies'],
            'fact_signatures': parsed['fact_signatures'],
            'verdict': 'green',
            'returncode': 0,
            'diagnostic': 'GREEN',
            'timed_out': False,
            'timeout_scope': None,
            'timeout_seconds': 30,
            'source': str(src_path),
            'log': str(log_path),
            'wall_ms': 5,
            'check_scope': 'committed-prefix-and-incremental-batch',
            'incremental': PROTOCOL,
            'prefix_sha256': hashlib.sha256(self.base.encode()).hexdigest(),
            'delta_sha256': hashlib.sha256(suffix.encode()).hexdigest(),
            'audited_facts': list(names),
            'worker': self.name,
        })

    def check_sketch(self, source, admitted_names, *, timeout=None):
        self.index += 1
        src_path = self.checker.work_dir / f'{self.index}.sketch.thy'
        log_path = self.checker.work_dir / f'{self.index}.sketch.log'
        src_path.parent.mkdir(parents=True, exist_ok=True)
        src_path.write_text(source, encoding='utf-8')
        ok = 'FAIL_SKETCH' not in source
        ans = 'CONDITIONAL' if ok else 'RED\nSketch failed'
        log_path.write_text(ans + '\n', encoding='utf-8')
        return {
            'verdict': 'green' if ok else 'red',
            'returncode': 0 if ok else 1,
            'diagnostic': ans,
            'source': str(src_path),
            'log': str(log_path),
            'wall_ms': 4,
            'check_scope': 'conditional-sketch-with-certified-prefix',
            'publishable': False,
            'incremental': True,
        }


class _MockProofEvaluator:
    """Evaluates deterministic proof markers:
    - `by (fail_step)` -> RED
    - `using <name> by ...` -> checks `<name>` is already defined as a real lemma (not oops!) in `prefix + suffix`
      and records `<theory>.<name>` in direct Thm_Deps!
    - `(* mention <name> *) by simp` -> GREEN with empty Thm_Deps (textual mention only!)
    """

    def __init__(self):
        self.gates = {}  # lemma_name -> (entered_event, release_event)

    def evaluate(self, theory_label, prefix, suffix, names):
        import re
        if 'fail_giant' in suffix:
            return 'red', {}, 'RED\nProof failed!\n' + ('  subgoal_line_detail x y z = foo_bar_baz\n' * 1100)
        if 'fail_step' in suffix:
            return 'red', {}, 'RED\nFailed to finish proof'

        # Collect facts genuinely proved (not ending in oops) in prefix
        established = set()
        for m in re.finditer(
            r'(?:lemma|theorem|corollary|proposition)\s+([A-Za-z0-9_\'.]+)\s*:[\s\S]*?(?=(?:lemma|theorem|corollary|proposition)\s|\Z)',
            prefix,
        ):
            chunk = m.group(0)
            if not re.search(r'\boops\b', chunk):
                established.add(m.group(1))

        deps_by_name = {}
        for name in names:
            used = re.findall(r'\busing_dep_([A-Za-z0-9_\'.]+)\b', suffix)
            for u in used:
                if u not in established:
                    return 'red', {}, f'RED\nUndefined fact: {u!r}'
            deps_by_name[name] = [(f'{theory_label}.{u}', 0) for u in used]
            established.add(name)
        return 'green', deps_by_name, 'GREEN'


def _mock_checker_factory(evaluator: _MockProofEvaluator):
    def factory(theory_root, work_dir, heaps_dir, package):
        checker = object.__new__(IsabelleChecker)
        checker.theory_id = package['theory']
        checker.work_dir = work_dir
        checker.generated_dir = theory_root / 'generated'
        checker.generated_dir.mkdir(parents=True, exist_ok=True)
        checker.timeout = 30
        checker.batch_candidate_timeout = 30
        checker.previous_theories = []
        checker.import_all_previous = False
        checker.base_session = 'HOL'
        checker.base_import = 'Main'
        return checker

    return factory


class TheoryConstructionDeterministicTests(unittest.TestCase):
    def setUp(self):
        self._orig_bw = None
        import regen.checker.batch_checker as bc_mod
        import regen.construction.sketch as sk_mod
        self._bc_mod = bc_mod
        self._sk_mod = sk_mod
        self._orig_bw = bc_mod.BatchWorker
        self._orig_sk_bw = sk_mod.BatchWorker
        self.evaluator = _MockProofEvaluator()

        evaluator = self.evaluator

        def make_bw(checker, source, names, imports):
            return _ControlledMockWorker(checker, source, names, imports, evaluator)

        bc_mod.BatchWorker = make_bw
        sk_mod.BatchWorker = make_bw

    def tearDown(self):
        self._bc_mod.BatchWorker = self._orig_bw
        self._sk_mod.BatchWorker = self._orig_sk_bw

    @staticmethod
    def _sample_package(theory='T_Alpha', slot='Generated_01.thy', specs=('A', 'B', 'C')):
        return {
            'theory': theory,
            'file_slot': slot,
            'contracts': [
                {
                    'contract_id': f'spec_{s}',
                    'name': f'goal_{s.lower()}',
                    'exact_statement': f'lemma goal_{s.lower()}: "True"',
                    'contract_owned_context': [],
                }
                for s in specs
            ],
        }

    def test_C1_same_batch_sequential_visibility(self):
        with tempfile.TemporaryDirectory(prefix='regen-c1-') as tmp:
            root = Path(tmp)
            pool = NativeCheckerPool(root / 'pool', max_llm_workers=2, native_slots=1)
            try:
                ws = TheoryWorkspace(
                    root, 'T_C1', self._sample_package('T_C1', 'Generated_01.thy', ('A', 'B', 'C')),
                    checker_factory=_mock_checker_factory(self.evaluator), pool=pool,
                )
                w1 = ws.acquire_lease('worker-1')
                base_sha = w1.read_summary()['source_sha256']

                # Round 1: A fails, B cites A, C is independent -> A fails, B fails (no placeholder leak), C GREEN
                edited = w1.edit_proofs([
                    {'entry_id': 'spec_A', 'proof_body': 'by (simp add: fail_step)'},
                    {'entry_id': 'spec_B', 'proof_body': 'by (simp add: using_dep_goal_a)'},
                    {'entry_id': 'spec_C', 'proof_body': 'by simp'},
                ], base_sha256=base_sha)

                sub1 = w1.submit_check(source_sha256=edited['source_sha256'])
                res1 = w1.wait_check(sub1['task_id'])['result']
                self.assertEqual(res1['new_green'], ['spec_C'])
                by_id1 = {r['entry_id']: r for r in res1['entry_results']}
                self.assertEqual(by_id1['spec_A']['verdict'], 'red')
                self.assertEqual(by_id1['spec_B']['verdict'], 'red')
                self.assertEqual(by_id1['spec_C']['verdict'], 'green')

                # Round 2: Repair A and submit [A, B] together -> A commits first, B sees real GREEN A in same batch!
                sha2 = w1.read_summary()['source_sha256']
                edited2 = w1.edit_proof('spec_A', 'by simp', base_sha256=sha2)
                sub2 = w1.submit_check(['spec_A', 'spec_B'], source_sha256=edited2['source_sha256'])
                res2 = w1.wait_check(sub2['task_id'])['result']
                self.assertEqual(res2['new_green'], ['spec_A', 'spec_B'])
                self.assertEqual(w1.read_summary()['accepted_order'], ['spec_C', 'spec_A', 'spec_B'])
            finally:
                pool.close()

    def test_C2_async_edit_entry_gate_and_open_draft_preservation(self):
        with tempfile.TemporaryDirectory(prefix='regen-c2-') as tmp:
            root = Path(tmp)
            pool = NativeCheckerPool(root / 'pool', max_llm_workers=2, native_slots=1)
            try:
                ws = TheoryWorkspace(
                    root, 'T_C2', self._sample_package('T_C2', 'Generated_01.thy', ('P', 'A', 'B')),
                    checker_factory=_mock_checker_factory(self.evaluator), pool=pool,
                )
                w1 = ws.acquire_lease('worker-1')
                # First establish P as an already-GREEN predecessor
                e0 = w1.edit_proof('spec_P', 'by simp', base_sha256=w1.read_summary()['source_sha256'])
                t0 = w1.submit_check(['spec_P'], source_sha256=e0['source_sha256'])
                self.assertEqual(w1.wait_check(t0['task_id'])['result']['new_green'], ['spec_P'])

                # Now hold check of A mid-flight
                entered, release = threading.Event(), threading.Event()
                self.evaluator.gates['goal_a'] = (entered, release)
                e1 = w1.edit_proof('spec_A', 'by simp', base_sha256=w1.read_summary()['source_sha256'])
                t1 = w1.submit_check(['spec_A'], source_sha256=e1['source_sha256'])
                self.assertTrue(entered.wait(timeout=5))
                try:
                    cur_sha = w1.read_summary()['source_sha256']
                    # 1. Editing A itself -> rejected at entry gate
                    with self.assertRaises(ReservedByPendingCheckError):
                        w1.edit_proof('spec_A', 'by auto', base_sha256=cur_sha)
                    # 2. Editing already-GREEN P -> rejected at entry gate
                    with self.assertRaises(ReservedByPendingCheckError):
                        w1.edit_proof('spec_P', 'by auto', base_sha256=cur_sha)
                    # 3. Structural helper addition -> rejected at entry gate
                    with self.assertRaises(ReservedByPendingCheckError):
                        w1.add_helper(
                            helper_id='h1',
                            statement='lemma h1: "True"',
                            intended_consumers=['spec_B'],
                            base_sha256=cur_sha,
                        )
                    # 4. Import edit -> rejected at entry gate
                    with self.assertRaises(ReservedByPendingCheckError):
                        w1.edit_imports(['Main', 'HOL.List'])
                    # 5. Editing unselected open slot B IS allowed!
                    eb = w1.edit_proof('spec_B', 'by fastforce', base_sha256=cur_sha)
                    self.assertNotEqual(eb['source_sha256'], cur_sha)
                finally:
                    release.set()

                done = w1.wait_check(t1['task_id'])['result']
                self.assertEqual(done['new_green'], ['spec_A'])
                # B's draft edit made while A was checking is preserved intact!
                self.assertEqual(w1.read_entry('spec_B')['proof_body'], 'by fastforce')
                self.assertEqual(w1.read_summary()['accepted_order'], ['spec_P', 'spec_A'])
            finally:
                pool.close()

    def test_C3_conditional_sketch_isolation(self):
        with tempfile.TemporaryDirectory(prefix='regen-c3-') as tmp:
            root = Path(tmp)
            pool = NativeCheckerPool(root / 'pool', max_llm_workers=1, native_slots=1)
            published_experiences = []
            try:
                ws = TheoryWorkspace(
                    root, 'T_C3', self._sample_package('T_C3', 'Generated_01.thy', ('A',)),
                    checker_factory=_mock_checker_factory(self.evaluator),
                    pool=pool,
                    experience_publisher=published_experiences.append,
                )
                w1 = ws.acquire_lease('worker-1')
                h_res = w1.add_helper(
                    helper_id='H_cand',
                    statement='lemma h_cand: "True"',
                    intended_consumers=['spec_A'],
                    base_sha256=w1.read_summary()['source_sha256'],
                )
                a_res = w1.edit_proof(
                    'spec_A', 'by (simp add: using_dep_h_cand)', base_sha256=h_res['source_sha256']
                )
                sketch = w1.check_sketch(
                    target_entry_id='spec_A',
                    helper_ids=['H_cand'],
                    source_sha256=a_res['source_sha256'],
                )
                self.assertTrue(sketch['conditional_closed'])
                # Zero Local GREEN, zero published experience, zero consumption recorded!
                summary = w1.read_summary()
                self.assertEqual(summary['accepted_order'], [])
                self.assertEqual(published_experiences, [])
                self.assertEqual(summary['consumption']['actual_edges'], [])

                # Now prove H_cand and spec_A for real -> independent receipts & experience records
                eh = w1.edit_proof('H_cand', 'by simp', base_sha256=summary['source_sha256'])
                sub = w1.submit_check(['H_cand', 'spec_A'], source_sha256=eh['source_sha256'])
                res = w1.wait_check(sub['task_id'])['result']
                self.assertEqual(res['new_green'], ['H_cand', 'spec_A'])
                revs = {r['entry_id']: r['proof_revision_id'] for r in res['entry_results']}
                self.assertNotEqual(revs['H_cand'], revs['spec_A'])
                self.assertEqual(len(published_experiences), 2)
                self.assertEqual(
                    [(e['consumer_id'], e['helper_id']) for e in w1.read_summary()['consumption']['actual_edges']],
                    [('spec_A', 'H_cand')],
                )
            finally:
                pool.close()

    def test_C4_helper_generalization_and_actual_consumption_positive_negative_nontransitive(self):
        with tempfile.TemporaryDirectory(prefix='regen-c4-') as tmp:
            root = Path(tmp)
            pool = NativeCheckerPool(root / 'pool', max_llm_workers=1, native_slots=1)
            try:
                ws = TheoryWorkspace(
                    root, 'T_C4',
                    self._sample_package('T_C4', 'Generated_01.thy', ('A', 'B1', 'B2', 'B3')),
                    checker_factory=_mock_checker_factory(self.evaluator), pool=pool,
                )
                w1 = ws.acquire_lease('worker-1')

                # 1. Existing concrete helper H_conc is already GREEN and keeps its own identity
                hc = w1.add_helper(
                    helper_id='H_conc',
                    statement='lemma h_conc: "True"',
                    intended_consumers=['spec_A'],
                    proof_body='by simp',
                    base_sha256=w1.read_summary()['source_sha256'],
                )
                tc = w1.submit_check(['H_conc'], source_sha256=hc['source_sha256'])
                conc_rev = w1.wait_check(tc['task_id'])['result']['entry_results'][0]['proof_revision_id']

                # 2. Agent creates generalized H_gen initially intending spec_A
                hg = w1.add_helper(
                    helper_id='H_gen',
                    statement='lemma h_gen: "True"',
                    intended_consumers=['spec_A'],
                    proof_body='by simp',
                    generalized_from={'helper_id': 'H_conc', 'parameterized': 'i < n'},
                    base_sha256=w1.read_summary()['source_sha256'],
                )
                # H_gen immediately enters Local GREEN upon passing native check (before any consumer uses it)
                tg = w1.submit_check(['H_gen'], source_sha256=hg['source_sha256'])
                self.assertEqual(w1.wait_check(tg['task_id'])['result']['new_green'], ['H_gen'])
                rep_before = w1.read_summary()['consumption']['helpers']['H_gen']
                self.assertIsNotNone(rep_before['accepted_revision_id'])
                self.assertFalse(rep_before['verified_generalization'])

                # 3. Intermediate helper K uses H_gen; B3 uses K (must NOT count as direct B3 -> H_gen!)
                hk = w1.add_helper(
                    helper_id='H_mid',
                    statement='lemma h_mid: "True"',
                    intended_consumers=['spec_B3'],
                    proof_body='by (simp add: using_dep_h_gen)',
                    before_entry_id='spec_B3',
                    base_sha256=w1.read_summary()['source_sha256'],
                )
                # 4. A takes independent route; B1 actually uses H_gen; B2 mentions h_gen only in comment/text; B3 uses H_mid
                eb = w1.edit_proofs([
                    {'entry_id': 'spec_A', 'proof_body': 'by simp'},
                    {'entry_id': 'spec_B1', 'proof_body': 'by (simp add: using_dep_h_gen)'},
                    {'entry_id': 'spec_B2', 'proof_body': '(* textual mention h_gen *) by simp'},
                    {'entry_id': 'spec_B3', 'proof_body': 'by (simp add: using_dep_h_mid)'},
                ], base_sha256=hk['source_sha256'])
                tb = w1.submit_check(
                    ['H_mid', 'spec_A', 'spec_B1', 'spec_B2', 'spec_B3'],
                    source_sha256=eb['source_sha256'],
                )
                done = w1.wait_check(tb['task_id'])
                self.assertEqual(
                    done['result']['new_green'],
                    ['spec_A', 'spec_B1', 'spec_B2', 'H_mid', 'spec_B3'],
                )

                # Re-delivering / re-reading the receipt must NOT inflate counts
                ws.redeliver_receipt(tb['task_id'])
                ws.redeliver_receipt(tb['task_id'])

                report = w1.read_summary()['consumption']
                # Development intent A -> H_gen preserved
                self.assertIn(
                    {'consumer_id': 'spec_A', 'helper_id': 'H_gen', 'helper_name': 'h_gen'},
                    report['intended_edges'],
                )
                # Actual consumption of H_gen: ONLY H_mid and spec_B1 (excludes spec_A, excludes textual B2, excludes transitive B3!)
                hgen_info = report['helpers']['H_gen']
                self.assertEqual(set(hgen_info['actual_consumers']), {'H_mid', 'spec_B1'})
                self.assertEqual(hgen_info['actual_use_count'], 2)
                self.assertTrue(hgen_info['verified_generalization'])
                # Concrete H_conc kept its original revision untouched
                self.assertEqual(report['helpers']['H_conc']['accepted_revision_id'], conc_rev)
            finally:
                pool.close()

    def test_C5a_and_C5b_voluntary_yield_and_abnormal_lease_takeover(self):
        with tempfile.TemporaryDirectory(prefix='regen-c5-') as tmp:
            root = Path(tmp)
            pool = NativeCheckerPool(root / 'pool', max_llm_workers=2, native_slots=1)
            try:
                # --- C5a: Voluntary yield & clean reload from persistent disk ---
                ws1 = TheoryWorkspace(
                    root, 'T_C5', self._sample_package('T_C5', 'Generated_01.thy', ('A', 'B')),
                    checker_factory=_mock_checker_factory(self.evaluator), pool=pool,
                )
                w1 = ws1.acquire_lease('worker-1')
                h1 = w1.add_helper(
                    helper_id='H_saved',
                    statement='lemma h_saved: "True"',
                    intended_consumers=['spec_A'],
                    proof_body='by simp',
                    base_sha256=w1.read_summary()['source_sha256'],
                    cost_tokens=420,
                )
                th = w1.submit_check(['H_saved'], source_sha256=h1['source_sha256'])
                w1.wait_check(th['task_id'])
                ea = w1.edit_proof('spec_A', '(* draft in progress *) by simp',
                                   base_sha256=w1.read_summary()['source_sha256'], cost_tokens=180)
                w1.advance_library_cursor(17)
                ckpt = w1.yield_theory('Paused after proving H_saved', library_cursor=999)
                self.assertEqual(ckpt['library_cursor'], 17)

                # Late edit from yielded Worker 1 is rejected
                with self.assertRaises(StaleLeaseError):
                    w1.edit_proof('spec_A', 'by auto', base_sha256=ea['source_sha256'])

                # Reload a brand-new TheoryWorkspace instance from disk (zero shared controller memory!)
                ws_reloaded = TheoryWorkspace(
                    root, 'T_C5', self._sample_package('T_C5', 'Generated_01.thy', ('A', 'B')),
                    checker_factory=_mock_checker_factory(self.evaluator), pool=pool,
                )
                w2 = ws_reloaded.acquire_lease('worker-2')
                sum2 = w2.read_summary()
                self.assertEqual(sum2['accepted_order'], ['H_saved'])
                self.assertEqual(sum2['cost_ledger']['tokens'], 600)
                self.assertIn('draft in progress', w2.read_entry('spec_A')['proof_body'])

                # --- C5b: Forced takeover rejects late background commit inside critical section! ---
                entered, release = threading.Event(), threading.Event()
                self.evaluator.gates['goal_a'] = (entered, release)
                sub_a = w2.submit_check(['spec_A'], source_sha256=sum2['source_sha256'])
                self.assertTrue(entered.wait(timeout=5))

                # Revoke Worker 2's lease while goal_a check is still running in background!
                ws_reloaded.force_revoke_lease()
                w3 = ws_reloaded.acquire_lease('worker-3')

                # Late edit by evicted Worker 2 rejected
                with self.assertRaises(StaleLeaseError):
                    w2.edit_proof('spec_B', 'by simp', base_sha256=sum2['source_sha256'])

                # Unblock Worker 2's check -> evaluates GREEN in worker, then hits commit_entry_critical -> StaleLeaseError!
                release.set()
                finished = ws_reloaded.wait_check(sub_a['task_id'])
                self.assertEqual(finished['status'], 'error')
                self.assertIn('StaleLeaseError', finished.get('error_type', '') + finished.get('diagnostic', ''))

                # Previously committed H_saved is preserved, while evicted Worker 2's spec_A did NOT commit!
                self.assertEqual(w3.read_summary()['accepted_order'], ['H_saved'])
            finally:
                pool.close()

    def test_M_Race_migration_drains_inflight_B_and_fences_helper_edits(self):
        with tempfile.TemporaryDirectory(prefix='regen-mrace-') as tmp:
            root = Path(tmp)
            pool = NativeCheckerPool(root / 'pool', max_llm_workers=2, native_slots=1)
            try:
                src = TheoryWorkspace(
                    root, 'T_Src', self._sample_package('T_Src', 'Generated_01.thy', ('A', 'B')),
                    checker_factory=_mock_checker_factory(self.evaluator), pool=pool,
                )
                dst = TheoryWorkspace(
                    root, 'T_Dst', self._sample_package('T_Dst', 'Generated_02.thy', ('D',)),
                    checker_factory=_mock_checker_factory(self.evaluator), pool=pool,
                )
                w_src = src.acquire_lease('worker-src')

                # Reading spec_A does NOT freeze its unstarted status
                _ = w_src.read_entry('spec_A')
                self.assertEqual(w_src.read_summary()['spec_status']['spec_A'], 'unstarted')
                old_rev = w_src.ownership_revision

                # Missing or external intended_consumers on add_helper rejected atomically
                with self.assertRaises(ValueError):
                    w_src.add_helper(
                        helper_id='H_bad1', statement='lemma h_bad1: "True"',
                        intended_consumers=[], base_sha256=w_src.read_summary()['source_sha256'],
                    )
                with self.assertRaises(ValueError):
                    w_src.add_helper(
                        helper_id='H_bad2', statement='lemma h_bad2: "True"',
                        intended_consumers=['spec_D'], base_sha256=w_src.read_summary()['source_sha256'],
                    )

                # Start in-flight check on spec_B while concurrently migrating unstarted spec_A!
                entered_b, release_b = threading.Event(), threading.Event()
                self.evaluator.gates['goal_b'] = (entered_b, release_b)
                eb = w_src.edit_proof('spec_B', 'by simp', base_sha256=w_src.read_summary()['source_sha256'])
                tb = w_src.submit_check(['spec_B'], source_sha256=eb['source_sha256'])
                self.assertTrue(entered_b.wait(timeout=5))

                mig_result = {}

                def run_migration():
                    mig_result['out'] = migrate_unstarted_spec(src, dst, 'spec_A')

                mig_thread = threading.Thread(target=run_migration)
                mig_thread.start()
                time.sleep(0.1)
                # Migration MUST still be waiting for spec_B's check to drain!
                self.assertTrue(mig_thread.is_alive())

                release_b.set()
                mig_thread.join(timeout=10)
                self.assertFalse(mig_thread.is_alive())
                self.assertEqual(mig_result['out']['migrated_spec_id'], 'spec_A')

                # Crucial assertion: spec_B's in-flight GREEN receipt was NOT killed by spec_A's migration!
                self.assertEqual(w_src.read_summary()['accepted_order'], ['spec_B'])
                self.assertNotIn('spec_A', w_src.read_summary()['spec_status'])
                self.assertEqual(dst.summary_view()['spec_status']['spec_A'], 'unstarted')

                # Stale edit on T_Src using pre-migration ownership_revision is rejected
                with self.assertRaises(StaleOwnershipError):
                    w_src.add_helper(
                        helper_id='H_late',
                        statement='lemma h_late: "True"',
                        intended_consumers=['spec_A'],
                        base_sha256=w_src.read_summary()['source_sha256'],
                        ownership_revision=old_rev,
                    )

                # Forward race on T_Dst: creating first helper for spec_A marks it in_progress and blocks migration back!
                w_dst = dst.acquire_lease('worker-dst')
                w_dst.add_helper(
                    helper_id='H_for_a',
                    statement='lemma h_for_a: "True"',
                    intended_consumers=['spec_A'],
                    base_sha256=w_dst.read_summary()['source_sha256'],
                )
                self.assertEqual(w_dst.read_summary()['spec_status']['spec_A'], 'in_progress')
                with self.assertRaises(MigrationRejectedError):
                    migrate_unstarted_spec(dst, src, 'spec_A')
            finally:
                pool.close()


LIVE_DATASET_ROOT = Path(
    '/home/lijun/seL4-docker-main/.worktrees/semantic-base-repository-planning/'
    'reports/regen/refine-planning-input-current'
)
MAIN_VERIFICATION_ROOT = Path('/home/lijun/seL4-docker-main/verification')


def _resolve_live_asset(rel_path: str, fallback: Path | None = None) -> Path:
    candidate = (LIVE_DATASET_ROOT / rel_path).resolve()
    if candidate.exists():
        return candidate
    if fallback is not None and fallback.exists():
        return fallback.resolve()
    return candidate


def _live_semantic_base_checker_factory(heap_copy_timings: dict | None = None):
    """Build real Docker-isolated IsabelleChecker instances over Semantic_Base."""
    import json
    ctx = json.loads((LIVE_DATASET_ROOT / 'checker-context.json').read_text(encoding='utf-8'))
    resolved_heaps = _resolve_live_asset(ctx['paths']['heaps'])
    resolved_l4v = _resolve_live_asset(ctx['paths']['l4v'], MAIN_VERIFICATION_ROOT / 'l4v')
    resolved_sem = _resolve_live_asset(ctx['paths']['semantic_workspace'])
    resolved_isa = _resolve_live_asset(ctx['paths']['isabelle'], MAIN_VERIFICATION_ROOT / 'isabelle')

    def factory(theory_root: Path, work_dir: Path, heaps_dir: Path, package: dict):
        # Parent heap copy timed separately per Theory (copying only frozen parent heaps, never Generated_*)
        t_copy = time.monotonic()
        heaps_dir.mkdir(parents=True, exist_ok=True)
        for arch_dir in resolved_heaps.iterdir():
            if not arch_dir.is_dir():
                continue
            dst_arch = heaps_dir / arch_dir.name
            (dst_arch / 'log').mkdir(parents=True, exist_ok=True)
            for item in arch_dir.iterdir():
                if item.is_file() and not item.name.startswith('Generated_'):
                    dst_f = dst_arch / item.name
                    if not dst_f.exists():
                        shutil.copy2(item, dst_f)
            log_dir = arch_dir / 'log'
            if log_dir.is_dir():
                for lf in log_dir.iterdir():
                    if lf.is_file() and not lf.name.startswith('Generated_'):
                        dst_lf = dst_arch / 'log' / lf.name
                        if not dst_lf.exists():
                            shutil.copy2(lf, dst_lf)
        if heap_copy_timings is not None:
            heap_copy_timings[package['theory']] = round(time.monotonic() - t_copy, 4)

        return IsabelleChecker(
            work_dir,
            work_dir,
            image=ctx['image'],
            architecture=ctx['architecture'],
            timeout=180,
            generated_dir=theory_root / 'generated',
            heaps_dir=heaps_dir,
            l4v_dir=resolved_l4v,
            semantic_workspace=resolved_sem,
            base_session=ctx['base_session'],
            base_import=ctx['base_import'],
            base_catalog=ctx['base_catalog'],
            isabelle_dir=resolved_isa,
        )

    return factory


@unittest.skipUnless(
    (LIVE_DATASET_ROOT / 'checker-context.json').is_file()
    and _resolve_live_asset('checker-assets/heaps').is_dir()
    and _resolve_live_asset('checker-assets/l4v', MAIN_VERIFICATION_ROOT / 'l4v').is_dir()
    and _resolve_live_asset('checker-assets/isabelle', MAIN_VERIFICATION_ROOT / 'isabelle').is_dir(),
    'requires prepared Semantic_Base checker-context, l4v, and Isabelle assets',
)
class TheoryConstructionLiveIsabelleTests(unittest.TestCase):
    def test_live_isabelle_C3_C4_v3_dependencies_and_P1Slot_P2Slots_overlap(self):
        with tempfile.TemporaryDirectory(prefix='regen-live-construction-') as tmp:
            root = Path(tmp)
            heap_copy_timings = {}
            factory = _live_semantic_base_checker_factory(heap_copy_timings)

            # --- Part 1: Live Isabelle C3 (sketch) + C4 (v3 Thm_Deps direct named deps vs textual mention) ---
            pool1 = NativeCheckerPool(
                root / 'pool-1slot', max_llm_workers=2, native_slots=1, threads=2, memory_mb=8192
            )
            try:
                pkg_c4 = {
                    'theory': 'T_Live_C4',
                    'file_slot': 'Generated_01.thy',
                    'contracts': [
                        {
                            'contract_id': 'spec_B1',
                            'name': 'goal_b1',
                            'exact_statement': 'lemma goal_b1: "(3::nat) < 5 \\<Longrightarrow> (3::nat) + 1 \\<le> 5"',
                            'contract_owned_context': [],
                        },
                        {
                            'contract_id': 'spec_B2',
                            'name': 'goal_b2',
                            'exact_statement': 'lemma goal_b2: "(x::nat) + 0 = x"',
                            'contract_owned_context': [],
                        },
                    ],
                }
                ws_c4 = TheoryWorkspace(root / 'run-c4', 'T_Live_C4', pkg_c4, checker_factory=factory, pool=pool1)
                sess = ws_c4.acquire_lease('worker-1')

                # Add generalized helper h_gen: "i < n ==> i + 1 <= n"
                h_add = sess.add_helper(
                    helper_id='H_gen',
                    statement='lemma h_gen: "(i::nat) < n \\<Longrightarrow> i + 1 \\<le> n"',
                    intended_consumers=['spec_B1'],
                    generalized_from={'concrete': '3 < n'},
                    base_sha256=sess.read_summary()['source_sha256'],
                )
                # Conditional sketch of B1 assuming unproved H_gen
                e_sk = sess.edit_proof('spec_B1', 'by (rule h_gen)', base_sha256=h_add['source_sha256'])
                sk_res = sess.check_sketch(
                    target_entry_id='spec_B1', helper_ids=['H_gen'], source_sha256=e_sk['source_sha256']
                )
                self.assertTrue(sk_res['conditional_closed'], sk_res)
                self.assertEqual(sess.read_summary()['accepted_order'], [])

                # Now prove H_gen for real, B1 using h_gen, and B2 only mentioning h_gen in a comment!
                e_real = sess.edit_proofs([
                    {'entry_id': 'H_gen', 'proof_body': 'by simp'},
                    {'entry_id': 'spec_B1', 'proof_body': 'by (rule h_gen)'},
                    {'entry_id': 'spec_B2', 'proof_body': '(* mentions h_gen in script text *) by simp'},
                ], base_sha256=e_sk['source_sha256'])
                t_c4 = sess.submit_check(['H_gen', 'spec_B1', 'spec_B2'], source_sha256=e_real['source_sha256'])
                r_c4 = sess.wait_check(t_c4['task_id'], timeout=180)['result']
                self.assertEqual(r_c4['new_green'], ['H_gen', 'spec_B1', 'spec_B2'], r_c4)

                rep = sess.read_summary()['consumption']
                self.assertEqual(rep['helpers']['H_gen']['actual_consumers'], ['spec_B1'])
                self.assertTrue(rep['helpers']['H_gen']['verified_generalization'])

                # --- Part 1b: P-1Slot queueing check (2 theories, 1 Checker slot) ---
                pkg_q1 = {
                    'theory': 'T_Q1', 'file_slot': 'Generated_02.thy',
                    'contracts': [{'contract_id': 'q1', 'name': 'goal_q1', 'exact_statement': 'lemma goal_q1: "True"', 'contract_owned_context': []}],
                }
                pkg_q2 = {
                    'theory': 'T_Q2', 'file_slot': 'Generated_03.thy',
                    'contracts': [{'contract_id': 'q2', 'name': 'goal_q2', 'exact_statement': 'lemma goal_q2: "True"', 'contract_owned_context': []}],
                }
                ws_q1 = TheoryWorkspace(root / 'run-c4', 'T_Q1', pkg_q1, checker_factory=factory, pool=pool1)
                ws_q2 = TheoryWorkspace(root / 'run-c4', 'T_Q2', pkg_q2, checker_factory=factory, pool=pool1)
                sq1, sq2 = ws_q1.acquire_lease('w-q1'), ws_q2.acquire_lease('w-q2')
                eq1 = sq1.edit_proof('q1', 'by simp', base_sha256=sq1.read_summary()['source_sha256'])
                eq2 = sq2.edit_proof('q2', 'by simp', base_sha256=sq2.read_summary()['source_sha256'])
                tq1 = sq1.submit_check(['q1'], source_sha256=eq1['source_sha256'])
                tq2 = sq2.submit_check(['q2'], source_sha256=eq2['source_sha256'])
                self.assertEqual(sq1.wait_check(tq1['task_id'], timeout=180)['result']['new_green'], ['q1'])
                self.assertEqual(sq2.wait_check(tq2['task_id'], timeout=180)['result']['new_green'], ['q2'])
            finally:
                pool1.close()

            # --- Part 2: P-2Slots (2 LLM Workers + 2 Checker Slots) genuine overlap & same-short-name isolation ---
            pool2 = NativeCheckerPool(
                root / 'pool-2slots', max_llm_workers=2, native_slots=2, threads=2, memory_mb=8192
            )
            try:
                pkg_a = {
                    'theory': 'T_Par_A',
                    'file_slot': 'Generated_11.thy',
                    'contracts': [{
                        'contract_id': 'spec_pa',
                        'name': 'goal_par',
                        'exact_statement': 'lemma goal_par: "length (replicate (120::nat) True) = 120 \\<and> True"',
                        'contract_owned_context': [],
                    }],
                }
                pkg_b = {
                    'theory': 'T_Par_B',
                    'file_slot': 'Generated_12.thy',
                    'contracts': [{
                        'contract_id': 'spec_pb',
                        'name': 'goal_par',
                        'exact_statement': 'lemma goal_par: "length (replicate (120::nat) True) = 999"',
                        'contract_owned_context': [],
                    }],
                }
                ws_a = TheoryWorkspace(root / 'run-2slots', 'T_Par_A', pkg_a, checker_factory=factory, pool=pool2)
                ws_b = TheoryWorkspace(root / 'run-2slots', 'T_Par_B', pkg_b, checker_factory=factory, pool=pool2)
                sa = ws_a.acquire_lease('worker-A')
                sb = ws_b.acquire_lease('worker-B')

                ha = sa.add_helper(
                    helper_id='H_same',
                    statement='lemma shared_h: "length (replicate (120::nat) True) = 120"',
                    intended_consumers=['spec_pa'],
                    proof_body='by (simp add: eval_nat_numeral)',
                    base_sha256=sa.read_summary()['source_sha256'],
                )
                ea = sa.edit_proof(
                    'spec_pa', 'using shared_h by simp', base_sha256=ha['source_sha256']
                )

                hb = sb.add_helper(
                    helper_id='H_same',
                    statement='lemma shared_h: "length (replicate (120::nat) True) = 999"',
                    intended_consumers=['spec_pb'],
                    proof_body='by (simp add: eval_nat_numeral)',
                    base_sha256=sb.read_summary()['source_sha256'],
                )
                eb = sb.edit_proof(
                    'spec_pb', 'using shared_h by simp', base_sha256=hb['source_sha256']
                )

                barrier = threading.Barrier(2)

                def run_a():
                    barrier.wait(timeout=10)
                    sub = sa.submit_check(['H_same', 'spec_pa'], source_sha256=ea['source_sha256'])
                    return sa.wait_check(sub['task_id'], timeout=180)

                def run_b():
                    barrier.wait(timeout=10)
                    sub = sb.submit_check(['H_same', 'spec_pb'], source_sha256=eb['source_sha256'])
                    return sb.wait_check(sub['task_id'], timeout=180)

                with ThreadPoolExecutor(max_workers=2) as ex:
                    fa = ex.submit(run_a)
                    fb = ex.submit(run_b)
                    out_a = fa.result()
                    out_b = fb.result()

                self.assertIn('T_Par_A', heap_copy_timings)
                self.assertIn('T_Par_B', heap_copy_timings)
                self.assertEqual(out_a['result']['new_green'], ['H_same', 'spec_pa'], out_a)
                self.assertEqual(out_b['result']['new_green'], [], out_b)
                self.assertEqual(sa.read_summary()['accepted_order'], ['H_same', 'spec_pa'])
                self.assertEqual(sb.read_summary()['accepted_order'], [])

                # Verify ML-side native_progress and request_id / worker identity on each Theory's results
                er_a = out_a['result']['entry_results']
                er_b = out_b['result']['entry_results']
                prog_a = er_a[0].get('native_progress')
                prog_b = er_b[0].get('native_progress')
                self.assertIsInstance(prog_a, dict, er_a[0])
                self.assertIsInstance(prog_b, dict, er_b[0])
                self.assertTrue(prog_a.get('phase_seconds'), prog_a)
                self.assertTrue(prog_b.get('phase_seconds'), prog_b)
                req_a = er_a[0]['request_id']
                req_b = er_b[0]['request_id']
                self.assertTrue(req_a and req_b and req_a != req_b)
                self.assertNotEqual(er_a[0]['worker'], er_b[0]['worker'])

                # Verify genuine time-interval overlap in native Isabelle execution across two distinct BatchWorker containers!
                events = pool2.snapshot_events()
                self.assertEqual(pool2.resources.peak_active, 2, events)
                intervals = {}
                workers_by_theory = {}
                for ev in events:
                    th = ev['theory']
                    if ev['event'] in {'isabelle_batch_wait_started', 'native_request_started'}:
                        intervals.setdefault(th, [ev['monotonic'], None])
                        if ev.get('worker'):
                            workers_by_theory[th] = ev['worker']
                        elif isinstance(ev.get('binding'), dict) and ev['binding'].get('worker'):
                            workers_by_theory[th] = ev['binding']['worker']
                    if ev['event'] in {'isabelle_batch_wait_finished', 'native_request_finished'}:
                        if th in intervals:
                            intervals[th][1] = ev['monotonic']

                self.assertIn('T_Par_A', intervals)
                self.assertIn('T_Par_B', intervals)
                self.assertNotEqual(workers_by_theory.get('T_Par_A'), workers_by_theory.get('T_Par_B'))
                overlap_start = max(intervals['T_Par_A'][0], intervals['T_Par_B'][0])
                overlap_end = min(intervals['T_Par_A'][1], intervals['T_Par_B'][1])
                self.assertLess(
                    overlap_start, overlap_end,
                    f'Expected overlapping native Isabelle intervals, got {intervals}',
                )

                # Standalone clean cold rebuild reproduces Theory A's accepted result!
                state_a = ws_a.journal.replay()
                from regen.checker.proof_batches import _render
                clean_source = _render(
                    state_a['graph'], state_a['proofs'], ws_a.checker.imports(), 'Clean_Rebuild_A'
                )
                cold = IsabelleChecker._check.__wrapped__(ws_a.checker, clean_source, 'Clean_Rebuild_A')
                self.assertEqual(cold['verdict'], 'green', cold)
            finally:
                pool2.close()


if __name__ == '__main__':
    unittest.main()
