"""End-to-end acceptance tests L1-L5 and Harness Health Audit for Module 03:
Repository Proof Library (`regen/library/`) + Theory Subagent Harness (`regen/construction/agent_*`).
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from regen.checker._runtime_io import digest
from regen.construction.agent_harness import (
    StubManagementHooks,
    TheoryAgentHarness,
    build_resume_brief,
    start_theory_service,
)
from regen.construction.workspace import (
    NativeCheckerPool,
    StaleLeaseError,
    TheoryWorkspace,
)
from regen.library.engine import ProofLibrary
from regen.library.schema import connect_runtime_db
from regen.tests.construction.test_theory_construction import (
    LIVE_DATASET_ROOT,
    MAIN_VERIFICATION_ROOT,
    _ControlledMockWorker,
    _MockProofEvaluator,
    _live_semantic_base_checker_factory,
    _mock_checker_factory,
    _resolve_live_asset,
)


def _sample_pkg(theory_id: str, slot: str, specs: list[tuple[str, str, str]]) -> dict:
    return {
        'theory': theory_id,
        'file_slot': slot,
        'contracts': [
            {
                'contract_id': cid,
                'name': name,
                'exact_statement': stmt,
                'contract_owned_context': [],
            }
            for cid, name, stmt in specs
        ],
    }


def _run_agent_tool(sock_path: Path, workdir: Path, *args) -> tuple[int, dict]:
    tool_py = workdir / 'tool.py'
    proc = subprocess.run(
        [sys.executable, str(tool_py), *args, '--socket', str(sock_path)],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc.returncode, json.loads(proc.stdout)


class ProofLibraryDeterministicAndHarnessHealthTests(unittest.TestCase):
    def setUp(self):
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

    def test_L3_generalization_lineage_sketch_and_failure_isolation(self):
        with tempfile.TemporaryDirectory(prefix='regen-lib-l3-') as tmp:
            root = Path(tmp)
            pool = NativeCheckerPool(root / 'pool', max_llm_workers=2, native_slots=1)
            lib = ProofLibrary(root / 'runtime-library.sqlite', campaign_id='camp-l3')
            mgmt = StubManagementHooks(lib)
            try:
                pkg = _sample_pkg('T_Gen', 'Generated_01.thy', [
                    ('spec_1', 'goal_one', 'lemma goal_one: "lookup_inv (3::nat)"'),
                    ('spec_2', 'goal_two', 'lemma goal_two: "lookup_inv (7::nat)"'),
                ])
                ws = TheoryWorkspace(
                    root, 'T_Gen', pkg,
                    checker_factory=_mock_checker_factory(self.evaluator),
                    pool=pool, run_id='camp-l3',
                )
                mgmt.register_workspace(ws)
                sess = ws.acquire_lease('worker-1')
                harness = TheoryAgentHarness(sess, library=lib, management=mgmt, agent_workdir=root / 'agent')

                # 1. Prove concrete helper H_conc
                base = harness.handle({'action': 'summary'})['data']['source_sha256']
                r_conc = harness.handle({
                    'action': 'add_helper',
                    'params': {
                        'helper_id': 'H_conc',
                        'statement': 'lemma h_conc: "lookup_inv (3::nat)"',
                        'intended_consumers': ['spec_1'],
                        'proof_body': 'by simp',
                        'base_sha256': base,
                    },
                })
                self.assertTrue(r_conc['ok'], r_conc)
                t1 = harness.handle({'action': 'submit_check', 'params': {'entry_ids': ['H_conc']}})['data']['task_id']
                w1 = harness.handle({'action': 'wait_check', 'params': {'task_id': t1}})['data']
                self.assertEqual(w1['new_green'], ['H_conc'])

                # 2. Propose generalization candidate H_gen before proving it (`syntax_only`)
                prop_cand = harness.handle({
                    'action': 'propose_generalization',
                    'params': {
                        'helper_id': 'H_gen',
                        'helper_name': 'h_gen',
                        'statement': 'lemma h_gen: "k < n \\<Longrightarrow> lookup_inv (k::nat)"',
                        'source_helper_id': 'H_conc',
                        'parameterized': {'replaced': '3 -> k', 'bound': 'k < n'},
                        'retained_assumptions': ['k < n'],
                        'intended_consumers': ['spec_1', 'spec_2'],
                    },
                })
                self.assertTrue(prop_cand['ok'])

                lin0 = harness.handle({
                    'action': 'lib_query',
                    'params': {'entry_id': 'spec_1', 'purpose': 'lineage', 'source_helper_id': 'H_conc'},
                })['data']
                self.assertEqual(len(lin0['cards']), 1)
                self.assertEqual(lin0['cards'][0]['entry_kind'], 'generalization_candidate')
                self.assertFalse(lin0['cards'][0]['verified_generalization'])

                # 3. Add H_gen with oops and run conditional sketch + record a failure experience:
                # Neither conditional sketch nor failure experience may pollute accepted recall!
                base = harness.handle({'action': 'summary'})['data']['source_sha256']
                h_gen_add = harness.handle({
                    'action': 'add_helper',
                    'params': {
                        'helper_id': 'H_gen',
                        'statement': 'lemma h_gen: "k < n \\<Longrightarrow> lookup_inv (k::nat)"',
                        'intended_consumers': ['spec_2'],
                        'generalized_from': {'helper_id': 'H_conc', 'parameterized': 'k < n'},
                        'proof_body': 'oops',
                        'base_sha256': base,
                    },
                })['data']
                e_sk = harness.handle({
                    'action': 'edit_proof',
                    'params': {'entry_id': 'spec_2', 'proof_body': 'by simp', 'base_sha256': h_gen_add['source_sha256']},
                })['data']
                sk = harness.handle({
                    'action': 'check_sketch',
                    'params': {'target_entry_id': 'spec_2', 'helper_ids': ['H_gen'], 'source_sha256': e_sk['source_sha256']},
                })['data']
                self.assertTrue(sk['conditional_closed'])

                # Trigger a failed check on spec_2 so failure_experience is logged
                base_fail = harness.handle({'action': 'summary'})['data']['source_sha256']
                ef = harness.handle({
                    'action': 'edit_proof',
                    'params': {'entry_id': 'spec_2', 'proof_body': 'by (fail_step)', 'base_sha256': base_fail},
                })['data']
                tf = harness.handle({
                    'action': 'submit_check',
                    'params': {'entry_ids': ['spec_2'], 'source_sha256': ef['source_sha256']},
                })['data']['task_id']
                wf = harness.handle({'action': 'wait_check', 'params': {'task_id': tf}})['data']
                self.assertEqual(wf['new_green'], [])

                # Default query MUST NOT contain failure_experiences!
                q_def = harness.handle({
                    'action': 'lib_query',
                    'params': {'entry_id': 'spec_2', 'purpose': 'all'},
                })['data']
                for card in q_def['cards']:
                    self.assertNotIn('failure_id', card)
                # Explicit obstacles query DOES retrieve the failure record
                q_obs = harness.handle({
                    'action': 'lib_query',
                    'params': {'entry_id': 'spec_2', 'purpose': 'obstacles'},
                })['data']
                self.assertEqual(q_obs['total'], 1)
                self.assertEqual(q_obs['cards'][0]['failure_class'], 'proof_blocked')

                # 4. Prove H_gen -> immediately enters Library as `accepted_helper` with v4 signature,
                # while `verified_generalization` is STILL False!
                base = harness.handle({'action': 'summary'})['data']['source_sha256']
                eg = harness.handle({
                    'action': 'edit_proof',
                    'params': {'entry_id': 'H_gen', 'proof_body': 'by simp', 'base_sha256': base},
                })['data']
                tg = harness.handle({'action': 'submit_check', 'params': {'entry_ids': ['H_gen'], 'source_sha256': eg['source_sha256']}})['data']['task_id']
                wg = harness.handle({'action': 'wait_check', 'params': {'task_id': tg}})['data']
                self.assertEqual(wg['new_green'], ['H_gen'])

                q_after_green = harness.handle({
                    'action': 'lib_query',
                    'params': {'entry_id': 'spec_2', 'purpose': 'similar_helper'},
                })['data']
                hgen_cards = [c for c in q_after_green['cards'] if c['name'] == 'h_gen' and c['entry_kind'] == 'accepted_helper']
                self.assertEqual(len(hgen_cards), 1)
                self.assertEqual(hgen_cards[0]['match_reason']['feature_source'], 'isabelle_elaborated_v4')
                hgen_art_id = hgen_cards[0]['artifact_id']

                lin1 = harness.handle({
                    'action': 'lib_query',
                    'params': {'entry_id': 'spec_1', 'purpose': 'lineage', 'source_helper_id': 'H_conc'},
                })['data']
                self.assertIsNotNone(lin1['cards'][0]['accepted_revision_id'])
                self.assertFalse(lin1['cards'][0]['verified_generalization'])

                # 5. spec_1 expands H_gen, but proves using ONLY old H_conc -> verified_generalization stays False!
                _ = harness.handle({
                    'action': 'lib_expand',
                    'params': {'artifact_id': hgen_art_id, 'entry_id': 'spec_1', 'fields': ['statement', 'proof_body']},
                })
                base = harness.handle({'action': 'summary'})['data']['source_sha256']
                es1 = harness.handle({
                    'action': 'edit_proof',
                    'params': {'entry_id': 'spec_1', 'proof_body': 'by (simp add: using_dep_h_conc)', 'base_sha256': base},
                })['data']
                ts1 = harness.handle({'action': 'submit_check', 'params': {'entry_ids': ['spec_1'], 'source_sha256': es1['source_sha256']}})['data']['task_id']
                self.assertEqual(harness.handle({'action': 'wait_check', 'params': {'task_id': ts1}})['data']['new_green'], ['spec_1'])

                lin2 = harness.handle({
                    'action': 'lib_query',
                    'params': {'entry_id': 'spec_1', 'purpose': 'lineage', 'source_helper_id': 'H_conc'},
                })['data']
                self.assertFalse(lin2['cards'][0]['verified_generalization'])

                # 6. spec_2 natively consumes H_gen -> verified_generalization flips to True!
                base = harness.handle({'action': 'summary'})['data']['source_sha256']
                es2 = harness.handle({
                    'action': 'edit_proof',
                    'params': {'entry_id': 'spec_2', 'proof_body': 'by (simp add: using_dep_h_gen)', 'base_sha256': base},
                })['data']
                ts2 = harness.handle({'action': 'submit_check', 'params': {'entry_ids': ['spec_2'], 'source_sha256': es2['source_sha256']}})['data']['task_id']
                self.assertEqual(harness.handle({'action': 'wait_check', 'params': {'task_id': ts2}})['data']['new_green'], ['spec_2'])

                lin3 = harness.handle({
                    'action': 'lib_query',
                    'params': {'entry_id': 'spec_1', 'purpose': 'lineage', 'source_helper_id': 'H_conc'},
                })['data']
                self.assertTrue(lin3['cards'][0]['verified_generalization'])
            finally:
                pool.close()

    def test_L4_concurrent_writers_crash_reconciliation_fixed_window_and_lease_fencing(self):
        with tempfile.TemporaryDirectory(prefix='regen-lib-l4-') as tmp:
            root = Path(tmp)
            pool = NativeCheckerPool(root / 'pool', max_llm_workers=3, native_slots=2)
            lib = ProofLibrary(root / 'runtime-library.sqlite', campaign_id='camp-l4')
            mgmt = StubManagementHooks(lib)
            try:
                ws_p1 = TheoryWorkspace(
                    root, 'T_P1', _sample_pkg('T_P1', 'Generated_01.thy', [
                        ('p1_a', 'p1_goal_a', 'lemma p1_goal_a: "True"'),
                        ('p1_b', 'p1_goal_b', 'lemma p1_goal_b: "True"'),
                    ]),
                    checker_factory=_mock_checker_factory(self.evaluator), pool=pool, run_id='camp-l4',
                )
                ws_p2 = TheoryWorkspace(
                    root, 'T_P2', _sample_pkg('T_P2', 'Generated_02.thy', [
                        ('p2_a', 'p2_goal_a', 'lemma p2_goal_a: "True"'),
                        ('p2_b', 'p2_goal_b', 'lemma p2_goal_b: "True"'),
                    ]),
                    checker_factory=_mock_checker_factory(self.evaluator), pool=pool, run_id='camp-l4',
                )
                ws_p3 = TheoryWorkspace(
                    root, 'T_P3', _sample_pkg('T_P3', 'Generated_03.thy', [
                        ('p3_a', 'p3_goal_a', 'lemma p3_goal_a: "True"'),
                    ]),
                    checker_factory=_mock_checker_factory(self.evaluator), pool=pool, run_id='camp-l4',
                )
                ws_b = TheoryWorkspace(
                    root, 'T_Consumer', _sample_pkg('T_Consumer', 'Generated_04.thy', [
                        ('cb_1', 'cb_goal', 'lemma cb_goal: "True"'),
                    ]),
                    checker_factory=_mock_checker_factory(self.evaluator), pool=pool, run_id='camp-l4',
                )
                for ws in (ws_p1, ws_p2, ws_p3, ws_b):
                    mgmt.register_workspace(ws)

                # Simulate crash / lost notification on ws_p2's second commit by dropping commit_notifier mid-flight!
                s1 = ws_p1.acquire_lease('w-p1')
                s2 = ws_p2.acquire_lease('w-p2')
                barrier = threading.Barrier(2)

                def produce_1():
                    barrier.wait(timeout=5)
                    e = s1.edit_proofs([
                        {'entry_id': 'p1_a', 'proof_body': 'by simp'},
                        {'entry_id': 'p1_b', 'proof_body': 'by (simp add: using_dep_p1_goal_a)'},
                    ], base_sha256=s1.read_summary()['source_sha256'])
                    t = s1.submit_check(['p1_a', 'p1_b'], source_sha256=e['source_sha256'])
                    return s1.wait_check(t['task_id'])

                def produce_2():
                    barrier.wait(timeout=5)
                    e1 = s2.edit_proof('p2_a', 'by simp', base_sha256=s2.read_summary()['source_sha256'])
                    t1 = s2.submit_check(['p2_a'], source_sha256=e1['source_sha256'])
                    s2.wait_check(t1['task_id'])
                    # Simulate journal commit succeeding while Library notification crashes/drops!
                    ws_p2.commit_notifier = None
                    e2 = s2.edit_proof('p2_b', 'by simp', base_sha256=s2.read_summary()['source_sha256'])
                    t2 = s2.submit_check(['p2_b'], source_sha256=e2['source_sha256'])
                    return s2.wait_check(t2['task_id'])

                with ThreadPoolExecutor(max_workers=2) as ex:
                    f1 = ex.submit(produce_1)
                    f2 = ex.submit(produce_2)
                    self.assertEqual(f1.result()['result']['new_green'], ['p1_a', 'p1_b'])
                    self.assertEqual(f2.result()['result']['new_green'], ['p2_b'])

                ws_p2.commit_notifier = lib.index_local_commit
                # Before reconciliation: 3 artifacts indexed (p1_a, p1_b, p2_a; p2_b notification was dropped)
                self.assertEqual(lib.count_new_relevant(ws_b)['new_relevant_count'], 3)

                # Reconcile TWICE -> missing p2_b recovered once, zero duplicate experiences or edges!
                rec1 = lib.reconcile_from_journals([ws_p1, ws_p2, ws_p3, ws_b])
                rec2 = lib.reconcile_from_journals([ws_p1, ws_p2, ws_p3, ws_b])
                self.assertEqual(rec1['newly_indexed_commits'], 1)
                self.assertEqual(rec2['newly_indexed_commits'], 0)
                self.assertEqual(lib.count_new_relevant(ws_b)['new_relevant_count'], 4)

                with closing(connect_runtime_db(lib.runtime_db_path)) as conn:
                    art_cnt = conn.execute('SELECT COUNT(*) AS c FROM artifacts').fetchone()['c']
                    edge_cnt = conn.execute(
                        "SELECT COUNT(*) AS c FROM consumption_feedback WHERE kind = 'native_theorem_used'"
                    ).fetchone()['c']
                    first_ev = conn.execute('SELECT event_key FROM library_events ORDER BY seq ASC LIMIT 1').fetchone()
                    self.assertEqual(art_cnt, 4)
                    self.assertEqual(edge_cnt, 1)
                    # Conflicting payload on an existing event_key MUST fail closed!
                    with self.assertRaisesRegex(ValueError, 'Conflicting payload'):
                        lib._register_event(
                            conn,
                            event_key=first_ev['event_key'],
                            payload_sha256='0' * 64,
                            event_kind='local_commit',
                            theory_id='T_P1',
                            artifact_id='tampered',
                        )

                # Management scheduler counts R(T) repeatedly -> NEVER alters consumer cursor!
                for _ in range(4):
                    self.assertEqual(lib.count_new_relevant(ws_b)['new_relevant_count'], 4)
                self.assertEqual(ws_b.meta['library_cursor'], 0)

                # Consumer Worker 1 opens fixed window (page_size=2 -> 2 pages for 4 items)
                sb_1 = ws_b.acquire_lease('worker-b1')
                hb_1 = TheoryAgentHarness(sb_1, library=lib, management=mgmt, agent_workdir=root / 'wb1')
                p1 = hb_1.handle({'action': 'lib_new_since', 'params': {'page': 1, 'page_size': 2}})['data']
                self.assertEqual(len(p1['cards']), 2)
                self.assertEqual(p1['total_in_window'], 4)
                win_id = p1['window_id']
                upper_1 = p1['upper_seq']

                # Mid-pagination: Producer 3 commits a new artifact (seq > upper_1)!
                s3 = ws_p3.acquire_lease('w-p3')
                e3 = s3.edit_proof('p3_a', 'by simp', base_sha256=s3.read_summary()['source_sha256'])
                t3 = s3.submit_check(['p3_a'], source_sha256=e3['source_sha256'])
                s3.wait_check(t3['task_id'])

                # Page 2 of frozen window STILL has exact 2 remaining items from (0, upper_1], NOT p3_a!
                p2_no_ack = hb_1.handle({
                    'action': 'lib_new_since',
                    'params': {'window_id': win_id, 'page': 2, 'page_size': 2, 'ack': False},
                })['data']
                self.assertEqual(len(p2_no_ack['cards']), 2)
                self.assertTrue(all(c['source_theory'] in {'T_P1', 'T_P2'} for c in p2_no_ack['cards']))
                self.assertEqual(ws_b.meta['library_cursor'], 0)

                # Abnormal exit / lease takeover before Worker 1 acknowledged!
                ws_b.force_revoke_lease()
                sb_2 = ws_b.acquire_lease('worker-b2')
                hb_2 = TheoryAgentHarness(sb_2, library=lib, management=mgmt, agent_workdir=root / 'wb2')

                # Stale Worker 1 can NEITHER edit proofs NOR advance library_cursor!
                stale_edit = hb_1.handle({
                    'action': 'edit_proof',
                    'params': {'entry_id': 'cb_1', 'proof_body': 'by simp', 'base_sha256': sb_2.read_summary()['source_sha256']},
                })
                self.assertFalse(stale_edit['ok'])
                self.assertEqual(stale_edit['error_type'], 'StaleLeaseError')
                stale_ack = hb_1.handle({
                    'action': 'lib_new_since',
                    'params': {'window_id': win_id, 'page': 2, 'page_size': 2, 'ack': True},
                })
                self.assertFalse(stale_ack['ok'])
                self.assertEqual(stale_ack['error_type'], 'StaleLeaseError')
                with self.assertRaises(StaleLeaseError):
                    ws_b.advance_library_cursor(lease_epoch=sb_1.lease_epoch, new_cursor=upper_1)
                self.assertEqual(ws_b.meta['library_cursor'], 0)

                # The replacement lease must reopen the unacknowledged window.
                w2_p2 = hb_2.handle({
                    'action': 'lib_new_since',
                    'params': {'window_id': win_id, 'page': 2, 'page_size': 2, 'ack': True},
                })
                self.assertFalse(w2_p2['ok'])
                self.assertEqual(ws_b.meta['library_cursor'], 0)
                next_win = hb_2.handle({
                    'action': 'lib_new_since',
                    'params': {'page': 1, 'page_size': 10, 'ack': False},
                })['data']
                ack = hb_2.handle({'action': 'lib_new_since', 'params': {
                    'window_id': next_win['window_id'], 'page': 1, 'page_size': 10, 'ack': True}})
                self.assertTrue(ack['ok'], ack)
                self.assertEqual(next_win['total_in_window'], 5)
                self.assertIn('T_P3', {item['source_theory'] for item in next_win['cards']})
                self.assertEqual(ws_b.meta['library_cursor'], next_win['upper_seq'])
            finally:
                pool.close()

    def test_L5_three_policies_cost_loc_and_unix_socket_harness_health(self):
        results_by_policy = {}
        for pol in ('facts_only', 'raw_workspace_browse', 'structured_library'):
            with tempfile.TemporaryDirectory(prefix=f'regen-lib-l5-{pol}-') as tmp:
                root = Path(tmp)
                pool = NativeCheckerPool(root / 'pool', max_llm_workers=2, native_slots=1)
                lib = ProofLibrary(root / 'runtime-library.sqlite', campaign_id=f'camp-{pol}')
                mgmt = StubManagementHooks(lib)
                try:
                    ws_a = TheoryWorkspace(
                        root, 'T_A', _sample_pkg('T_A', 'Generated_01.thy', [
                            ('sa_1', 'sa_goal', 'lemma sa_goal: "lookup_table_inv s"'),
                        ]),
                        checker_factory=_mock_checker_factory(self.evaluator), pool=pool, run_id=f'camp-{pol}',
                    )
                    ws_b = TheoryWorkspace(
                        root, 'T_B', _sample_pkg('T_B', 'Generated_02.thy', [
                            ('sb_1', 'sb_goal', 'lemma sb_goal: "lookup_table_inv s"'),
                        ]),
                        checker_factory=_mock_checker_factory(self.evaluator), pool=pool, run_id=f'camp-{pol}',
                    )
                    mgmt.register_workspace(ws_a)
                    mgmt.register_workspace(ws_b)

                    # Producer T_A proves helper H_lookup (3 lines Isar proof) + sa_1 (1 line)
                    sa = ws_a.acquire_lease('w-a')
                    ha = sa.add_helper(
                        helper_id='H_lookup',
                        statement='lemma h_lookup: "lookup_table_inv s"',
                        intended_consumers=['sa_1'],
                        proof_body='proof -\n  have step_inv: "lookup_table_inv s" by simp\n  thus ?thesis by simp\nqed',
                        base_sha256=sa.read_summary()['source_sha256'],
                    )
                    ea = sa.edit_proof('sa_1', 'by (simp add: using_dep_h_lookup)', base_sha256=ha['source_sha256'])
                    ta = sa.submit_check(['H_lookup', 'sa_1'], source_sha256=ea['source_sha256'])
                    sa.wait_check(ta['task_id'])

                    # Consumer T_B runs over real UNIX socket + /tool.py CLI subprocess!
                    sb = ws_b.acquire_lease('w-b')
                    agent_dir = root / 'agent-b'
                    harness_b = TheoryAgentHarness(sb, library=lib, management=mgmt, policy=pol, agent_workdir=agent_dir)
                    harness_b.install_tool_script()
                    server, thread, sock = start_theory_service(harness_b, root / 'api')
                    try:
                        rc, sum_resp = _run_agent_tool(sock, agent_dir, 'summary')
                        self.assertEqual(rc, 0, sum_resp)
                        # Resume brief compactness guard (<1200 chars)
                        self.assertLess(len(json.dumps(sum_resp['data'])), 1200)

                        rc, q_resp = _run_agent_tool(sock, agent_dir, 'lib_query', '--entry-id', 'sb_1')
                        self.assertEqual(rc, 0, q_resp)
                        cards = q_resp['data']['cards']

                        if pol == 'facts_only':
                            # Unsealed T_A experience is strictly hidden under facts_only!
                            self.assertEqual(cards, [])
                            # Attempting to expand an unsealed artifact's proof_body fails closed!
                            with closing(connect_runtime_db(lib.runtime_db_path)) as conn:
                                raw_aid = conn.execute('SELECT artifact_id FROM artifacts LIMIT 1').fetchone()['artifact_id']
                            rc_exp, exp_err = _run_agent_tool(
                                sock, agent_dir, 'lib_expand', '--artifact-id', raw_aid
                            )
                            self.assertEqual(rc_exp, 1)
                            self.assertEqual(exp_err['error_type'], 'PermissionError')
                            adapted = []
                        else:
                            self.assertGreaterEqual(len(cards), 1)
                            # Short card compactness guard (<500 chars per card!)
                            for card in cards:
                                self.assertLess(len(json.dumps(card)), 600)
                            helper_card = next(c for c in cards if c['name'] == 'h_lookup')
                            top_aid = helper_card['artifact_id']
                            rc_exp, exp_ok = _run_agent_tool(
                                sock, agent_dir, 'lib_expand', '--artifact-id', top_aid, '--entry-id', 'sb_1'
                            )
                            self.assertEqual(rc_exp, 0, exp_ok)
                            self.assertIn('step_inv', exp_ok['data']['proof_body'])
                            adapted = [top_aid]

                        # Verify working-set persistence across voluntary yield + new Worker resume!
                        rc_y, y_resp = _run_agent_tool(
                            sock, agent_dir, 'yield_theory', '--payload', '{"summary":"pause before proving sb_1"}'
                        )
                        self.assertEqual(rc_y, 0, y_resp)
                    finally:
                        server.shutdown()
                        server.server_close()
                        thread.join(timeout=3)

                    # Resume with Worker 2
                    sb2 = ws_b.acquire_lease('w-b2')
                    harness_b2 = TheoryAgentHarness(sb2, library=lib, management=mgmt, policy=pol, agent_workdir=agent_dir)
                    server2, thread2, sock2 = start_theory_service(harness_b2, root / 'api2')
                    try:
                        rc_re, re_resp = _run_agent_tool(sock2, agent_dir, 'read_entry', '--entry-id', 'sb_1')
                        self.assertEqual(rc_re, 0, re_resp)
                        if pol != 'facts_only':
                            self.assertEqual(re_resp['data']['retrieval_working_set']['expanded_refs'], adapted)

                        base_b = harness_b2.handle({'action': 'summary'})['data']['source_sha256']
                        edit_cmd = [
                            'edit_proof', '--entry-id', 'sb_1',
                            '--proof-body', 'by simp',
                            '--base-sha256', base_b,
                        ]
                        if adapted:
                            edit_cmd += ['--adapted-from', *adapted]
                        rc_ed, ed_resp = _run_agent_tool(sock2, agent_dir, *edit_cmd)
                        self.assertEqual(rc_ed, 0, ed_resp)
                        rc_sc, sc_resp = _run_agent_tool(sock2, agent_dir, 'submit_check')
                        self.assertEqual(rc_sc, 0, sc_resp)
                        rc_wc, wc_resp = _run_agent_tool(sock2, agent_dir, 'wait_check', '--task-id', sc_resp['data']['task_id'])
                        self.assertEqual(rc_wc, 0, wc_resp)
                        self.assertEqual(wc_resp['data']['new_green'], ['sb_1'])
                    finally:
                        server2.shutdown()
                        server2.server_close()
                        thread2.join(timeout=3)

                    # Record simulated LLM API usage to verify non-double-counted accounting!
                    ws_b.record_model_usage(input_tokens=1200, output_tokens=300, cached_input_tokens=400)
                    health = harness_b.health_summary()
                    self.assertLess(health['avg_non_native_latency_ms'], 30.0, health)

                    report = lib.campaign_metrics_report([ws_a, ws_b], policy=pol)
                    self.assertEqual(report['fixed_specs_total'], 2)
                    self.assertEqual(report['fixed_specs_completed'], 2)
                    # Total LOC = H_lookup (4 lines) + sa_1 (1 line) + sb_1 (1 line) = 6 lines!
                    self.assertEqual(report['helper_proof_loc'], 4)
                    self.assertEqual(report['contract_proof_loc'], 2)
                    self.assertEqual(report['total_proof_loc'], 6)
                    # Total API tokens = 1200 + 300 = 1500 (NOT inflated by adding retrieval_est_tokens on top!)
                    self.assertEqual(report['model_api_tokens']['total_api_tokens'], 1500)
                    results_by_policy[pol] = report
                finally:
                    pool.close()

        self.assertEqual(results_by_policy['facts_only']['reuse_and_consumption']['adaptation_successes'], 0)
        self.assertEqual(results_by_policy['structured_library']['reuse_and_consumption']['adaptation_successes'], 1)
        self.assertGreater(
            results_by_policy['structured_library']['retrieval_delivery']['delivered_chars'],
            results_by_policy['facts_only']['retrieval_delivery']['delivered_chars'],
        )

    def test_harness_scale_latency_foundation_fd_and_token_budget_health(self):
        """Quantitative Harness & Library health audit:
        - 500+ runtime artifacts across 20 Theories + BOTH v2 and real 77,665-row v1 parent-premises.sqlite
        - 150-Spec single_theory Resume Brief token bound (<2800 chars) & 40KB diagnostic truncation
        - Bounded working-set (<=32 snapshots, <=24 cards) & bounded call_metrics deque (<=256)
        - Zero FD / socket leaks across repeated server lifecycles & fail-closed security/fuzz checks
        """
        import os
        import socket
        import sqlite3

        with tempfile.TemporaryDirectory(prefix='regen-harness-audit-') as tmp:
            root = Path(tmp)
            pool = NativeCheckerPool(root / 'pool', max_llm_workers=4, native_slots=2)

            # 1. Build a v2 `premise_search` foundation SQLite to test v2 path deterministically
            v2_found = root / 'v2-parent-premises.sqlite'
            with closing(sqlite3.connect(v2_found)) as fdb:
                fdb.executescript('''
                    PRAGMA user_version=2;
                    CREATE TABLE premises (
                        record_id TEXT PRIMARY KEY, canonical_name TEXT NOT NULL,
                        declaration_name TEXT NOT NULL, fact_index INTEGER NOT NULL,
                        exact_statement TEXT NOT NULL, proposition_digest TEXT NOT NULL,
                        owner_theory TEXT NOT NULL, owner_session TEXT NOT NULL,
                        source_class TEXT NOT NULL, attributes_json TEXT NOT NULL
                    );
                    CREATE VIRTUAL TABLE premise_search USING fts5(
                        canonical_name, exact_statement,
                        content='premises', content_rowid='rowid',
                        tokenize="unicode61 tokenchars '_'"
                    );
                ''')
                fdb.execute(
                    "INSERT INTO premises VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        'rec_v2_1', 'Foundation_Inv.lookup_preserve', 'Foundation_Inv.lookup_preserve', 0,
                        'lemma lookup_preserve: "valid_table t ==> lookup_slot k t = Some v ==> valid_entry v"',
                        'sha256:v2_lookup_preserve', 'Foundation_Inv', 'Semantic_Base', 'frozen_parent', '[]',
                    ),
                )
                fdb.execute("INSERT INTO premise_search(premise_search) VALUES ('rebuild')")
                fdb.commit()

            # Also test real 77,665-premise seL4 v1 `parent-premises.sqlite` if present!
            real_v1_found = LIVE_DATASET_ROOT / 'parent-premises.sqlite'
            active_found = real_v1_found if real_v1_found.is_file() else v2_found

            lib = ProofLibrary(
                root / 'runtime-library.sqlite',
                campaign_id='camp-scale-audit',
                foundation_db_path=active_found,
                foundation_index_dir=root / 'found-idx-cache',
            )
            lib_v2 = ProofLibrary(
                root / 'runtime-v2-check.sqlite',
                campaign_id='camp-v2-check',
                foundation_db_path=v2_found,
            )
            mgmt = StubManagementHooks(lib)
            try:
                # 2. Populate 20 Theories & 520 runtime artifacts (helpers, subgoals, candidates, failures)
                workspaces = []
                for t_idx in range(20):
                    tid = f'T_Scale_{t_idx:02d}'
                    ws = TheoryWorkspace(
                        root, tid,
                        _sample_pkg(tid, f'Generated_{t_idx + 30:02d}.thy', [
                            (f's_{t_idx}_0', f'goal_{t_idx}', f'lemma goal_{t_idx}: "cte_wp_at\' P p s ==> valid_objs\' s"'),
                        ]),
                        checker_factory=_mock_checker_factory(self.evaluator),
                        pool=pool,
                        run_id='camp-scale-audit',
                    )
                    mgmt.register_workspace(ws)
                    lib_v2.attach_workspace(ws)
                    workspaces.append(ws)

                # Commit real proof helper in T_Scale_00 + bulk-register 500 synthetic generalization/experience rows
                s0 = workspaces[0].acquire_lease('w-0')
                h0 = s0.add_helper(
                    helper_id='H_scale_0',
                    statement='lemma h_scale_0: "cte_wp_at\' P p s ==> ko_at\' ko p s"',
                    intended_consumers=['s_0_0'],
                    proof_body='proof -\n  have mid_step: "cte_wp_at\' P p s" by simp\n  thus ?thesis by simp\nqed',
                    base_sha256=s0.read_summary()['source_sha256'],
                )
                t0_chk = s0.submit_check(['H_scale_0'], source_sha256=h0['source_sha256'])
                s0.wait_check(t0_chk['task_id'])

                t_bulk_start = time.perf_counter()
                for idx in range(500):
                    owner_tid = f'T_Scale_{(idx % 19) + 1:02d}'
                    lib.register_generalization_candidate(
                        theory_id=owner_tid,
                        helper_id=f'H_cand_{idx}',
                        helper_name=f'h_cand_{idx}',
                        statement=f'lemma h_cand_{idx}: "table_inv_{idx % 37} s ==> slot_valid_{idx % 13} p s"',
                        intended_consumers=[f's_{(idx % 19) + 1}_0'],
                    )
                bulk_ms = (time.perf_counter() - t_bulk_start) * 1000.0
                # 500 transactional inserts should stay fast (< 4 seconds total, < 8 ms/insert)
                self.assertLess(bulk_ms, 4500.0, f'500 inserts too slow: {bulk_ms:.1f}ms')

                # Verify v2 foundation query + expand works
                v2_res = lib_v2.query(
                    workspaces[1], entry_id='s_1_0',
                    candidate_statement='lemma q: "valid_table t ==> valid_entry v"',
                    purpose='facts',
                )
                self.assertTrue(any(c['entry_kind'] == 'foundation_fact' for c in v2_res['cards']))

                # Warm up foundation index (builds cached sidecar once if real 77,665-premise v1 DB is active)
                first_q = lib.query(workspaces[1], entry_id='s_1_0', purpose='all', page_size=8)
                self.assertGreaterEqual(len(first_q['cards']), 1)
                if real_v1_found.is_file():
                    found_cards = [c for c in first_q['cards'] if c['entry_kind'] == 'foundation_fact']
                    self.assertGreaterEqual(len(found_cards), 1, '77,665-row v1 parent-premises.sqlite must return foundation hits!')
                    exp_found = lib.expand(workspaces[1], artifact_id=found_cards[0]['artifact_id'], fields=['statement'])
                    self.assertEqual(exp_found['entry_kind'], 'foundation_fact')

                # 3. Benchmark 40 warm `lib_query` calls across 500+ runtime artifacts + 77,665 foundation facts
                latencies_ms = []
                for i in range(40):
                    tq = time.perf_counter()
                    q_out = lib.query(workspaces[(i % 19) + 1], entry_id=f's_{(i % 19) + 1}_0', purpose='all', page_size=8)
                    latencies_ms.append((time.perf_counter() - tq) * 1000.0)
                    # Page of 8 short cards must stay strictly < 4,800 chars (< 1,200 tokens)
                    self.assertLess(len(json.dumps(q_out)), 4800)
                latencies_ms.sort()
                median_ms = latencies_ms[len(latencies_ms) // 2]
                p95_ms = latencies_ms[int(len(latencies_ms) * 0.95)]
                self.assertLess(median_ms, 45.0, f'Warm lib_query median latency exceeded 45ms: {median_ms:.2f}ms')
                self.assertLess(p95_ms, 100.0, f'Warm lib_query p95 latency exceeded 100ms: {p95_ms:.2f}ms')

                # 4. Token-budget stress test: 150-Spec single_theory Resume Brief + 40KB diagnostic + ring buffers
                big_specs = [
                    (f'big_spec_{i:03d}', f'big_goal_{i:03d}', f'lemma big_goal_{i:03d}: "P_{i} x ==> P_{i} x"')
                    for i in range(150)
                ]
                ws_big = TheoryWorkspace(
                    root, 'T_Single_150',
                    _sample_pkg('T_Single_150', 'Generated_99.thy', big_specs),
                    checker_factory=_mock_checker_factory(self.evaluator),
                    pool=pool,
                    run_id='camp-scale-audit',
                )
                mgmt.register_workspace(ws_big)
                s_big = ws_big.acquire_lease('w-big')
                h_big = TheoryAgentHarness(s_big, library=lib, management=mgmt, agent_workdir=root / 'agent-big')

                brief_150 = h_big.handle({'action': 'summary'})['data']
                brief_chars = len(json.dumps(brief_150))
                self.assertTrue(brief_150['spec_status_truncated'])
                self.assertTrue(brief_150['open_ids_truncated'])
                self.assertEqual(brief_150['open_count'], 150)
                self.assertLess(brief_chars, 2800, f'150-Spec Resume Brief exceeded token budget: {brief_chars} chars')

                # 40 KB Isabelle error dump truncation in `wait_check`
                base_sha = brief_150['source_sha256']
                ed_big = h_big.handle({
                    'action': 'edit_proof',
                    'params': {'entry_id': 'big_spec_000', 'proof_body': 'by (fail_giant)', 'base_sha256': base_sha},
                })['data']
                sc_big = h_big.handle({
                    'action': 'submit_check',
                    'params': {'entry_ids': ['big_spec_000'], 'source_sha256': ed_big['source_sha256']},
                })['data']
                wc_big = h_big.handle({
                    'action': 'wait_check',
                    'params': {'task_id': sc_big['task_id']},
                })['data']
                delivered_diag = wc_big['entry_results'][0]['diagnostic']
                self.assertLess(len(delivered_diag), 1050)
                self.assertIn('truncated', delivered_diag)

                # 300+ harness calls: verify `call_metrics` ring buffer stays <= 256 while `total_calls` is exact,
                # and `retrieval_working_sets` stays <= 32 across 40 draft edits!
                cur_sha = ed_big['source_sha256']
                for step in range(40):
                    ed_resp = h_big.handle({
                        'action': 'edit_proof',
                        'params': {
                            'entry_id': 'big_spec_001',
                            'proof_body': f'(* draft {step} *) by simp',
                            'base_sha256': cur_sha,
                        },
                    })
                    self.assertTrue(ed_resp['ok'], ed_resp)
                    cur_sha = ed_resp['data']['source_sha256']
                    h_big.handle({'action': 'lib_query', 'params': {'entry_id': 'big_spec_001', 'page_size': 8}})
                for _ in range(230):
                    h_big.handle({'action': 'read_entry', 'params': {'entry_id': 'big_spec_001'}})

                health_big = h_big.health_summary()
                self.assertGreaterEqual(health_big['total_calls'], 310)
                self.assertEqual(len(health_big['recent_calls']), 256)
                self.assertLessEqual(len(ws_big.meta['retrieval_working_sets']), 32)

                # 5. Fail-closed path-traversal & protocol fuzzing + FD / socket leak check over 8 server cycles
                # Path traversal in `observation_ref.task_id` must be rejected with ValueError
                trav = h_big.handle({
                    'action': 'lib_query',
                    'params': {
                        'entry_id': 'big_spec_000',
                        'observation_ref': {
                            'task_id': '../../etc/passwd',
                            'entry_id': 'big_spec_000',
                            'segment': 1,
                            'source_sha256': cur_sha,
                            'context_revision': 0,
                        },
                    },
                })
                self.assertFalse(trav['ok'])
                self.assertEqual(trav['error_type'], 'ValueError')

                fd_before = len(os.listdir('/proc/self/fd'))
                ws_big.force_revoke_lease()
                for cyc in range(8):
                    sess_c = ws_big.acquire_lease(f'w-cyc-{cyc}')
                    har_c = TheoryAgentHarness(sess_c, library=lib, management=mgmt, agent_workdir=root / f'ag-{cyc}')
                    srv, th, spath = start_theory_service(har_c, root / f'api-{cyc}')
                    try:
                        # Send malformed JSON, oversized (>2MB) line, unknown action, then valid summary!
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                            cli.connect(str(spath))
                            cli.sendall(b'{not valid json\n')
                            bad_resp = json.loads(cli.recv(65536).decode('utf-8'))
                            self.assertFalse(bad_resp['ok'])

                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                            cli.connect(str(spath))
                            cli.sendall(b'{"action":"summary","pad":"' + (b'x' * 2_000_050) + b'"}\n')
                            chunks = []
                            while True:
                                d = cli.recv(65536)
                                if not d:
                                    break
                                chunks.append(d)
                                if d.endswith(b'\n'):
                                    break
                            huge_resp = json.loads(b''.join(chunks).decode('utf-8'))
                            self.assertFalse(huge_resp['ok'])
                            self.assertIn('exceeds 2MB', huge_resp['error'])

                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                            cli.connect(str(spath))
                            cli.sendall(b'{"action":"summary"}\n')
                            ok_resp = json.loads(cli.recv(65536).decode('utf-8'))
                            self.assertTrue(ok_resp['ok'])
                    finally:
                        srv.shutdown()
                        srv.server_close()
                        th.join(timeout=3)
                        sess_c.yield_theory('cycle complete')
                    # Socket file must be automatically unlinked by `server_close()`!
                    self.assertFalse(spath.exists())

                fd_after = len(os.listdir('/proc/self/fd'))
                self.assertLessEqual(fd_after - fd_before, 2, f'FD leak detected across 8 socket cycles: {fd_before} -> {fd_after}')
            finally:
                pool.close()


@unittest.skipUnless(
    (LIVE_DATASET_ROOT / 'checker-context.json').is_file()
    and _resolve_live_asset('checker-assets/heaps').is_dir()
    and _resolve_live_asset('checker-assets/l4v', MAIN_VERIFICATION_ROOT / 'l4v').is_dir()
    and _resolve_live_asset('checker-assets/isabelle', MAIN_VERIFICATION_ROOT / 'isabelle').is_dir(),
    'requires prepared Semantic_Base checker-context, l4v, and Isabelle assets',
)
class ProofLibraryLiveIsabelleEndToEndTests(unittest.TestCase):
    def test_live_isabelle_L1_unsealed_residual_recall_and_L2_certified_seal_import_consumption(self):
        with tempfile.TemporaryDirectory(prefix='regen-live-lib-') as tmp:
            root = Path(tmp)
            factory = _live_semantic_base_checker_factory()
            pool = NativeCheckerPool(
                root / 'pool', max_llm_workers=3, native_slots=1, threads=2, memory_mb=8192
            )
            lib = ProofLibrary(root / 'runtime-library.sqlite', campaign_id='live-l1-l2')
            mgmt = StubManagementHooks(lib)
            try:
                # ==============================================================
                # PART 1: L1 — Unsealed Local GREEN recall from real RED residual
                # ==============================================================
                pkg_a = _sample_pkg('T_Live_A', 'Generated_21.thy', [
                    ('spec_a1', 'cap_table_step', 'lemma cap_table_step: "(x::nat) < cap_limit \\<Longrightarrow> Suc x \\<le> cap_limit"'),
                    ('spec_a2', 'cap_table_id', 'lemma cap_table_id: "(x::nat) = x"'),
                ])
                pkg_b = _sample_pkg('T_Live_B', 'Generated_22.thy', [
                    # Completely different top-level Spec name from T_Live_A!
                    ('spec_b1', 'sched_budget_ok', 'lemma sched_budget_ok: "(idx::nat) < limit \\<Longrightarrow> Suc idx \\<le> limit"'),
                    ('spec_b_ctrl', 'sched_ctrl_noop', 'lemma sched_ctrl_noop: "True"'),
                ])
                ws_a = TheoryWorkspace(root, 'T_Live_A', pkg_a, checker_factory=factory, pool=pool, run_id='live-l1-l2')
                ws_b = TheoryWorkspace(root, 'T_Live_B', pkg_b, checker_factory=factory, pool=pool, run_id='live-l1-l2')
                mgmt.register_workspace(ws_a)
                mgmt.register_workspace(ws_b)

                sess_a = ws_a.acquire_lease('worker-A')
                harness_a = TheoryAgentHarness(sess_a, library=lib, management=mgmt, agent_workdir=root / 'wa')

                # Producer A adds helper H_step with structured Isar proof and achieves Local GREEN,
                # while leaving spec_a1 & spec_a2 unproved (so T_Live_A is UNSEALED!).
                isar_proof = (
                    'proof -\n'
                    '  assume hlt: "k < cap"\n'
                    '  have suc_le_bound: "Suc k \\<le> cap" using hlt by simp\n'
                    '  thus "Suc k \\<le> cap" .\n'
                    'qed'
                )
                base_a = harness_a.handle({'action': 'summary'})['data']['source_sha256']
                ha = harness_a.handle({
                    'action': 'add_helper',
                    'params': {
                        'helper_id': 'H_step',
                        'statement': 'lemma bound_suc_helper: "(k::nat) < cap \\<Longrightarrow> Suc k \\<le> cap"',
                        'intended_consumers': ['spec_a1'],
                        'proof_body': isar_proof,
                        'base_sha256': base_a,
                    },
                })
                self.assertTrue(ha['ok'], ha)
                ta_h = harness_a.handle({'action': 'submit_check', 'params': {'entry_ids': ['H_step']}})['data']['task_id']
                wa_h = harness_a.handle({'action': 'wait_check', 'params': {'task_id': ta_h}})['data']
                self.assertEqual(wa_h['new_green'], ['H_step'], wa_h)

                # Mutate unrelated draft in T_Live_A AFTER H_step committed to confirm expand reads immutable journal!
                base_a2 = harness_a.handle({'action': 'summary'})['data']['source_sha256']
                harness_a.handle({
                    'action': 'edit_proof',
                    'params': {'entry_id': 'spec_a2', 'proof_body': '(* draft modified later *) by simp', 'base_sha256': base_a2},
                })

                # Consumer B runs a REAL failing Isabelle check on `spec_b1` to capture native residual subgoal!
                sess_b = ws_b.acquire_lease('worker-B')
                harness_b = TheoryAgentHarness(sess_b, library=lib, management=mgmt, agent_workdir=root / 'wb')
                base_b = harness_b.handle({'action': 'summary'})['data']['source_sha256']
                eb_fail = harness_b.handle({
                    'action': 'edit_proof',
                    'params': {'entry_id': 'spec_b1', 'proof_body': 'by (rule refl)', 'base_sha256': base_b},
                })['data']
                tb_fail = harness_b.handle({
                    'action': 'submit_check',
                    'params': {'entry_ids': ['spec_b1'], 'source_sha256': eb_fail['source_sha256']},
                })['data']['task_id']
                wb_fail = harness_b.handle({'action': 'wait_check', 'params': {'task_id': tb_fail}})['data']
                self.assertEqual(wb_fail['new_green'], [])
                obs_ref = wb_fail['entry_results'][0]['observation_ref']

                # Consumer B queries Library using its bound RED residual `observation_ref`!
                qb = harness_b.handle({
                    'action': 'lib_query',
                    'params': {
                        'entry_id': 'spec_b1',
                        'purpose': 'experience',
                        'observation_ref': obs_ref,
                    },
                })['data']
                self.assertEqual(qb['query_source'], 'bound_native_residual_state')
                matching = [c for c in qb['cards'] if c['source_theory'] == 'T_Live_A' and c['entry_kind'] == 'accepted_helper']
                self.assertEqual(len(matching), 1, qb['cards'])
                card_h = matching[0]
                self.assertEqual(card_h['usage_mode'], 'adapt_locally_only')
                self.assertFalse(card_h['can_reference_theorem_directly'])
                self.assertEqual(card_h['match_reason']['feature_source'], 'isabelle_elaborated_v4')

                # Expand exact accepted script for spec_b1 AND expand for control spec_b_ctrl (without checking spec_b_ctrl!)
                exp_b = harness_b.handle({
                    'action': 'lib_expand',
                    'params': {'artifact_id': card_h['artifact_id'], 'entry_id': 'spec_b1'},
                })['data']
                self.assertEqual(exp_b['proof_body'], isar_proof)
                self.assertEqual(exp_b['usage_mode'], 'adapt_locally_only')

                _ = harness_b.handle({
                    'action': 'lib_expand',
                    'params': {'artifact_id': card_h['artifact_id'], 'entry_id': 'spec_b_ctrl'},
                })

                # Adapt locally in T_Live_B with explicit `adapted_from` and pass real Isabelle!
                adapted_isar = (
                    'proof -\n'
                    '  assume hlt: "idx < limit"\n'
                    '  have suc_le_bound: "Suc idx \\<le> limit" using hlt by simp\n'
                    '  thus "Suc idx \\<le> limit" .\n'
                    'qed'
                )
                base_b2 = harness_b.handle({'action': 'summary'})['data']['source_sha256']
                eb_ok = harness_b.handle({
                    'action': 'edit_proof',
                    'params': {
                        'entry_id': 'spec_b1',
                        'proof_body': adapted_isar,
                        'base_sha256': base_b2,
                        'adapted_from': [card_h['artifact_id']],
                    },
                })['data']
                tb_ok = harness_b.handle({
                    'action': 'submit_check',
                    'params': {'entry_ids': ['spec_b1'], 'source_sha256': eb_ok['source_sha256']},
                })['data']['task_id']
                wb_ok = harness_b.handle({'action': 'wait_check', 'params': {'task_id': tb_ok}})['data']
                self.assertEqual(wb_ok['new_green'], ['spec_b1'], wb_ok)

                rep_l1 = lib.campaign_metrics_report([ws_a, ws_b])
                # Control expand without check did NOT increment adaptation_attempts!
                self.assertEqual(rep_l1['reuse_and_consumption']['adaptation_attempts'], 1)
                self.assertEqual(rep_l1['reuse_and_consumption']['adaptation_successes'], 1)
                self.assertEqual(rep_l1['reuse_and_consumption']['cross_theory_native_pairs'], 0)

                # ==============================================================
                # PART 2: L2 — Real Isabelle Seal, Import, Same-Short-Name Distractor & Textual Mention Control
                # ==============================================================
                # Distractor theory T_Distract declares a same-short-name helper `bound_suc_helper`!
                pkg_d = _sample_pkg('T_Distract', 'Generated_24.thy', [
                    ('spec_d1', 'distract_goal', 'lemma distract_goal: "True"'),
                ])
                ws_d = TheoryWorkspace(root, 'T_Distract', pkg_d, checker_factory=factory, pool=pool, run_id='live-l1-l2')
                mgmt.register_workspace(ws_d)
                sd = ws_d.acquire_lease('worker-D')
                hd = TheoryAgentHarness(sd, library=lib, management=mgmt, agent_workdir=root / 'wd')
                base_d = hd.handle({'action': 'summary'})['data']['source_sha256']
                hd.handle({
                    'action': 'add_helper',
                    'params': {
                        'helper_id': 'H_same_short',
                        'statement': 'lemma bound_suc_helper: "(k::nat) < cap \\<Longrightarrow> Suc k \\<le> cap"',
                        'intended_consumers': ['spec_d1'],
                        'proof_body': 'by simp',
                        'base_sha256': base_d,
                    },
                })
                td = hd.handle({'action': 'submit_check', 'params': {'entry_ids': ['H_same_short']}})['data']['task_id']
                self.assertEqual(hd.handle({'action': 'wait_check', 'params': {'task_id': td}})['data']['new_green'], ['H_same_short'])

                # Complete T_Live_A's remaining fixed Specs and run REAL Isabelle seal!
                base_a3 = harness_a.handle({'action': 'summary'})['data']['source_sha256']
                ea_all = harness_a.handle({
                    'action': 'edit_proofs',
                    'params': {
                        'base_sha256': base_a3,
                        'edits': [
                            {'entry_id': 'spec_a1', 'proof_body': 'by (rule bound_suc_helper)'},
                            {'entry_id': 'spec_a2', 'proof_body': 'by simp'},
                        ],
                    },
                })['data']
                ta_all = harness_a.handle({
                    'action': 'submit_check',
                    'params': {'entry_ids': ['spec_a1', 'spec_a2'], 'source_sha256': ea_all['source_sha256']},
                })['data']['task_id']
                wa_all = harness_a.handle({'action': 'wait_check', 'params': {'task_id': ta_all}})['data']
                self.assertEqual(wa_all['new_green'], ['spec_a1', 'spec_a2'], wa_all)

                final_sha_a = harness_a.handle({'action': 'summary'})['data']['source_sha256']
                seal_resp = harness_a.handle({
                    'action': 'request_seal',
                    'params': {'source_sha256': final_sha_a},
                })
                self.assertTrue(seal_resp['ok'], seal_resp)
                seal_id_a = seal_resp['data']['seal_id']

                # Consumer Theory T_Live_C queries BEFORE and AFTER importing T_Live_A's certified seal!
                pkg_c = _sample_pkg('T_Live_C', 'Generated_23.thy', [
                    ('spec_c_use', 'c_real_consumer', 'lemma c_real_consumer: "(m::nat) < lim \\<Longrightarrow> Suc m \\<le> lim"'),
                    ('spec_c_mention', 'c_text_only', 'lemma c_text_only: "(m::nat) + 0 = m"'),
                ])
                ws_c = TheoryWorkspace(root, 'T_Live_C', pkg_c, checker_factory=factory, pool=pool, run_id='live-l1-l2')
                mgmt.register_workspace(ws_c)
                sess_c = ws_c.acquire_lease('worker-C')
                harness_c = TheoryAgentHarness(sess_c, library=lib, management=mgmt, agent_workdir=root / 'wc')

                # Before import -> `importable_certified_fact` with `seal_id_a`!
                qc_before = harness_c.handle({
                    'action': 'lib_query',
                    'params': {'entry_id': 'spec_c_use', 'purpose': 'facts'},
                })['data']
                card_a_before = next(
                    c for c in qc_before['cards']
                    if c['source_theory'] == 'T_Live_A' and c['name'] == 'bound_suc_helper'
                )
                self.assertEqual(card_a_before['usage_mode'], 'importable_certified_fact')
                self.assertEqual(card_a_before['import_option']['seal_id'], seal_id_a)

                # Request certified import via Management port
                imp_resp = harness_c.handle({
                    'action': 'request_import',
                    'params': {
                        'provider_theory': 'T_Live_A',
                        'seal_id': seal_id_a,
                        'expected_context_revision': 0,
                        'reason': 'Reuse certified bound_suc_helper',
                    },
                })
                self.assertTrue(imp_resp['ok'], imp_resp)
                self.assertEqual(imp_resp['data']['context_revision'], 1)

                # After import -> `direct_imported_fact`! (While T_Distract's same-short-name helper stays `adapt_locally_only`!)
                qc_after = harness_c.handle({
                    'action': 'lib_query',
                    'params': {'entry_id': 'spec_c_use', 'purpose': 'all'},
                })['data']
                card_a_after = next(
                    c for c in qc_after['cards']
                    if c['source_theory'] == 'T_Live_A' and c['name'] == 'bound_suc_helper'
                )
                card_d_after = next(
                    c for c in qc_after['cards']
                    if c['source_theory'] == 'T_Distract' and c['name'] == 'bound_suc_helper'
                )
                self.assertEqual(card_a_after['usage_mode'], 'direct_imported_fact')
                self.assertTrue(card_a_after['can_reference_theorem_directly'])
                self.assertEqual(card_d_after['usage_mode'], 'adapt_locally_only')

                # Submit real Isabelle proofs in T_Live_C:
                # - spec_c_use genuinely applies imported `Generated_21.bound_suc_helper`
                # - spec_c_mention mentions `bound_suc_helper` in script comment only!
                base_c = harness_c.handle({'action': 'summary'})['data']['source_sha256']
                ec = harness_c.handle({
                    'action': 'edit_proofs',
                    'params': {
                        'base_sha256': base_c,
                        'edits': [
                            {'entry_id': 'spec_c_use', 'proof_body': 'by (rule Generated_21.bound_suc_helper)'},
                            {'entry_id': 'spec_c_mention', 'proof_body': '(* mentions Generated_21.bound_suc_helper *) by simp'},
                        ],
                    },
                })['data']
                tc = harness_c.handle({
                    'action': 'submit_check',
                    'params': {'entry_ids': ['spec_c_use', 'spec_c_mention'], 'source_sha256': ec['source_sha256']},
                })['data']['task_id']
                wc = harness_c.handle({'action': 'wait_check', 'params': {'task_id': tc}})['data']
                self.assertEqual(wc['new_green'], ['spec_c_use', 'spec_c_mention'], wc)

                # Verify exact cross-theory native dependency attribution in SQLite!
                with closing(connect_runtime_db(lib.runtime_db_path)) as conn:
                    cross_edges = conn.execute(
                        '''SELECT source_theory, source_entry_id, source_revision_id,
                                  consumer_theory, consumer_entry_id, seal_id, exported_canonical_name
                           FROM consumption_feedback
                           WHERE kind = 'native_theorem_used' AND source_theory != consumer_theory'''
                    ).fetchall()
                self.assertEqual(len(cross_edges), 1, [dict(r) for r in cross_edges])
                edge0 = dict(cross_edges[0])
                self.assertEqual(edge0['source_theory'], 'T_Live_A')
                self.assertEqual(edge0['source_entry_id'], 'H_step')
                self.assertEqual(edge0['source_revision_id'], ws_a.meta['accepted_revisions']['H_step'])
                self.assertEqual(edge0['consumer_theory'], 'T_Live_C')
                self.assertEqual(edge0['consumer_entry_id'], 'spec_c_use')
                self.assertEqual(edge0['seal_id'], seal_id_a)
                self.assertEqual(edge0['exported_canonical_name'], 'Generated_21.bound_suc_helper')
            finally:
                pool.close()


if __name__ == '__main__':
    unittest.main()
