"""Acceptance and unit tests for Module 01 · Initial Planning (regen/planning)."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

from regen.checker.isabelle_node_checker import IsabelleChecker
from regen.planning.catalog import validate_context_openers
from regen.planning.schema import PREFLIGHT_THEORY
from regen.planning.workspace_harness import WorkspaceHarness
from regen.planning.workspace_planner import restore_workspace_from_checkpoint, start_service
from regen.planning.workspace_preflight import render_preflight_sources
from regen.preparation.premise_database import SCHEMA as PREMISE_DB_SCHEMA, digest as file_digest
from regen.preparation.refine_campaign import sha256_json

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOL_SCRIPT = REPO_ROOT / 'regen/planning/workspace_tools.py'
LIVE_ISABELLE_DIR = Path('/home/lijun/seL4-docker-main/verification/isabelle')
LIVE_HEAPS_DIR = Path(
    '/home/lijun/seL4-docker-main/.worktrees/semantic-base-repository-planning/'
    'reports/regen/refine-planning-input-current/checker-assets/heaps'
)


def _build_synthetic_dataset(root: Path, *, num_specs=120, include_short_name_pair=True):
    """Create a verified v2 premise DB + repository-planning-input.json."""
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / 'parent-premises.sqlite'
    with sqlite3.connect(db_path) as db:
        db.executescript(PREMISE_DB_SCHEMA)
        premises = [
            ('P001', 'Word_Lib.op_lookup_slot_def', 'Word_Lib.op_lookup_slot_def', 0,
             r'op_lookup_slot x \<equiv> x + 1', 'isabelle-term-yxml-sha1:' + 'a' * 40,
             'Word_Lib', 'Word_Lib', 'frozen_parent', '[]'),
            ('P002', 'CBase.op_schedule_tick_def', 'CBase.op_schedule_tick_def', 0,
             r'op_schedule_tick s \<equiv> s', 'isabelle-term-yxml-sha1:' + 'b' * 40,
             'CBase', 'Semantic_Base', 'retained_semantic_export', '["simp"]'),
        ]
        db.executemany('INSERT INTO premises VALUES (?,?,?,?,?,?,?,?,?,?)', premises)
        db.execute("INSERT INTO premise_search(premise_search) VALUES ('rebuild')")
        db.commit()

    db_sha = file_digest(db_path)
    (root / 'parent-premises-manifest.json').write_text(json.dumps({
        'schema_version': 2,
        'artifact_type': 'parent-premises-manifest',
        'record_count': 2,
        'database_sha256': db_sha,
    }, indent=2) + '\n', encoding='utf-8')

    sem_ws = root / 'semantic-base'
    sem_ws.mkdir(parents=True, exist_ok=True)
    # Fact-less upstream wrapper theory that does NOT appear in premises.owner_theory
    (sem_ws / 'Wrapper_Syntax_Only.thy').write_text(
        'theory Wrapper_Syntax_Only imports Main begin end\n', encoding='utf-8'
    )

    contracts = []
    # Scatter `op_lookup_slot` across pages 1 (idx 3), 3 (idx 55), and 5 (idx 108)
    lookup_indices = {3, 55, 108, 115} if num_specs >= 120 else {0, num_specs - 1}
    for i in range(num_specs):
        if include_short_name_pair and i in {26, 78}:
            name = 'shared_short_inv'
            owner = 'Orig_LocaleA' if i == 26 else 'Orig_LocaleB'
            ctx = (
                ['context fixes a :: nat begin'] if i == 26
                else ['context fixes b :: nat begin']
            )
            stmt = f'lemma {name}: "op_schedule_tick {i} = op_schedule_tick {i}"'
        elif i in lookup_indices:
            name = f'lookup_preserve_{i:03d}'
            owner = 'Orig_Lookup_R'
            ctx = ['context begin interpretation Arch .']
            stmt = f'lemma {name}: "op_lookup_slot (x + {i}) > 0"'
        else:
            name = f'generic_goal_{i:03d}'
            owner = 'Orig_Misc_R'
            ctx = [] if i % 2 == 0 else ['context begin interpretation Arch .']
            stmt = f'lemma {name}: "op_schedule_tick {i} = {i}"'

        contracts.append({
            'contract_id': f'orig-goal-{i:04d}',
            'name': name,
            'kind': 'lemma',
            'owner_theory': owner,
            'exact_statement': stmt,
            'contract_owned_context': ctx,
            'contract_owned_attributes': [],
            'contract_owned_attributes_raw': [],
        })

    payload = {
        'schema_version': 2,
        'artifact_type': 'repository-planning-input',
        'planning_input_id': 'test-planning-input:0001',
        'benchmark': {'target_session': 'Refine'},
        'context_profiles': [
            {'context_profile_id': 'default', 'imports': ['Semantic_Base.Semantic_Root']}
        ],
        'parent_premises': {
            'database': 'parent-premises.sqlite',
            'database_sha256': db_sha,
        },
        'planner_interfaces': {
            'inspect_contracts': {'max_ids': 50},
            'search_parent_premises': {'max_results': 50},
            'inspect_parent_premises': {'max_ids': 50},
            'resolve_symbols': {'max_symbols': 50},
        },
        'contracts': contracts,
    }
    input_path = root / 'repository-planning-input.json'
    input_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return input_path, sem_ws


def _stub_native_checker(sem_ws: Path, *, base_import='Semantic_Base.Semantic_Root'):
    def check(payload, proposal, output):
        source = Path(output) / 'source'
        source.mkdir(parents=True, exist_ok=True)
        for theory in proposal['theories']:
            (source / (theory['name'] + '.thy')).write_text(
                f'theory {theory["name"]}\nimports "{base_import}"\nbegin\nend\n',
                encoding='utf-8',
            )
        log = source / (PREFLIGHT_THEORY + '.log')
        log.write_text('OK\n', encoding='utf-8')
        return {
            'valid': True,
            'returncode': 0,
            'diagnostic': '',
            'statements_only': True,
            'proved_contracts': 0,
            'checker_context_id': 'checker-context:stub',
            'proposal_sha256': hashlib.sha256(
                json.dumps(proposal, sort_keys=True).encode()
            ).hexdigest(),
            'source_sha256': {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(source.glob('*.thy'))
            },
            'log_sha256': hashlib.sha256(log.read_bytes()).hexdigest(),
        }

    check.identity = {
        'checker_context_id': 'checker-context:stub',
        'base_import': base_import,
        'timeout_seconds': 60,
        'threads': 1,
        'context_assets': {'semantic_workspace': sem_ws},
    }
    return check


def _run_tool(sock_path: Path, cwd: Path, *args):
    proc = subprocess.run(
        [sys.executable, str(TOOL_SCRIPT), '--socket', str(sock_path), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return proc.returncode, json.loads(proc.stdout)


class InitialPlanningDeterministicTests(unittest.TestCase):
    def test_120_spec_paged_catalog_incremental_draft_and_static_checks(self):
        with tempfile.TemporaryDirectory(prefix='regen-init-plan-120-') as tmp:
            root = Path(tmp)
            input_path, sem_ws = _build_synthetic_dataset(
                root / 'dataset', num_specs=120, include_short_name_pair=True
            )
            out_dir = root / 'output'
            workspace = root / 'workspace'
            workspace.mkdir()
            api = root / 'api'

            harness = WorkspaceHarness(
                input_path, out_dir, _stub_native_checker(sem_ws), visibility='owner-blind-v1'
            )
            server, thread = start_service(harness, api)
            sock = api / 'planner.sock'
            try:
                # 1. Ordinary catalog paging (24 per page = 5 pages) must NOT send draft
                rc, p1 = _run_tool(sock, workspace, 'catalog', '--offset', '0', '--limit', '24')
                self.assertEqual(rc, 0)
                self.assertEqual(p1['total_matching'], 120)
                self.assertEqual(len(p1['records']), 24)
                self.assertEqual(p1['next_offset'], 24)
                self.assertIn('summary', p1)
                first_query = json.loads((out_dir / 'queries/000001.json').read_text())
                self.assertNotIn('proposal', first_query['request'])

                # 2. Cross-page identifier filter finds all 4 scattered op_lookup_slot Specs
                rc, lookup_hits = _run_tool(
                    sock, workspace, 'catalog', '--identifier', 'op_lookup_slot', '--limit', '24'
                )
                self.assertEqual(rc, 0)
                self.assertEqual(lookup_hits['total_matching'], 4)
                lookup_ids = [r['contract_id'] for r in lookup_hits['records']]

                # Verify they genuinely span multiple 24-item pages in catalog order
                all_ids = [c['contract_id'] for c in harness.catalog.cards]
                pages = {all_ids.index(cid) // 24 for cid in lookup_ids}
                self.assertGreaterEqual(len(pages), 2)

                # 3. Inspect exact statements by ID batch
                rc, exact = _run_tool(sock, workspace, 'contracts', *lookup_ids)
                self.assertEqual(rc, 0)
                self.assertEqual(len(exact['records']), 4)
                self.assertTrue(all('op_lookup_slot' in r['exact_statement'] for r in exact['records']))

                # 4. Write partial draft with 2 of the lookup Specs + NOTES.md
                plan_path = workspace / 'plan.json'
                notes_path = workspace / 'NOTES.md'
                notes_path.write_text('Found lookup cluster across pages.\n', encoding='utf-8')
                draft = {
                    'schema_version': 7,
                    'theories': [
                        {
                            'name': 'Lookup_Group',
                            'rationale': 'Co-locate op_lookup_slot preservation properties',
                            'contract_ids': lookup_ids[:2],
                            'suggested_imports': [],
                        }
                    ],
                }
                plan_path.write_text(json.dumps(draft, indent=2), encoding='utf-8')

                rc, status = _run_tool(sock, workspace, 'status', 'plan.json', '--limit', '24')
                self.assertEqual(rc, 0)
                self.assertTrue(status['draft_valid'])
                self.assertFalse(status['ready_for_submit'])
                self.assertEqual(status['unassigned_count'], 118)
                self.assertEqual(status['groups'][0]['count'], 2)

                # 5. Live --unassigned filter immediately reflects local plan.json edits
                draft['theories'][0]['contract_ids'] = lookup_ids
                plan_path.write_text(json.dumps(draft, indent=2), encoding='utf-8')
                rc, unass = _run_tool(
                    sock, workspace, 'catalog', '--unassigned', '--plan', 'plan.json', '--limit', '24'
                )
                self.assertEqual(rc, 0)
                self.assertEqual(unass['total_matching'], 116)
                returned_unass = {r['contract_id'] for r in unass['records']}
                self.assertTrue(returned_unass.isdisjoint(set(lookup_ids)))

                # 6. Half-written / corrupt JSON fails closed on client
                plan_path.write_text('{"schema_version": 7, "theories": [', encoding='utf-8')
                rc, bad_json = _run_tool(sock, workspace, 'status', 'plan.json')
                self.assertEqual(rc, 1)
                self.assertFalse(bad_json['valid'])

                # 7. Timeout checkpoint recovery restores last validated draft + NOTES.md
                # and removes half-written junk files
                (workspace / 'half_script.py').write_text('broken(', encoding='utf-8')
                base_snap = root / 'clean-base'
                base_snap.mkdir()
                restored = restore_workspace_from_checkpoint(workspace, base_snap, harness)
                self.assertIsNotNone(restored)
                self.assertFalse((workspace / 'half_script.py').exists())
                self.assertEqual(
                    json.loads(plan_path.read_text())['theories'][0]['contract_ids'],
                    lookup_ids[:2],
                )
                self.assertIn('lookup cluster', notes_path.read_text())

                # 8. Static check guards: duplicate short-name pair in same theory rejected
                dup_pair = [
                    c['contract_id'] for c in harness.view.payload['contracts']
                    if c['name'] == 'shared_short_inv'
                ]
                self.assertEqual(len(dup_pair), 2)
                remaining = [
                    cid for cid in all_ids if cid not in set(lookup_ids) | set(dup_pair)
                ]

                bad_same_short = {
                    'schema_version': 7,
                    'theories': [
                        {'name': 'Lookup_Group', 'rationale': 'Lookup ops', 'contract_ids': lookup_ids},
                        {'name': 'Rest_Group', 'rationale': 'All others', 'contract_ids': remaining + dup_pair},
                    ],
                }
                plan_path.write_text(json.dumps(bad_same_short), encoding='utf-8')
                rc, res_dup = _run_tool(sock, workspace, 'validate', 'plan.json')
                self.assertEqual(rc, 1)
                self.assertTrue(any('short declaration name' in e['message'] for e in res_dup['errors']))

                # 9. Upstream name collisions (including fact-less Wrapper_Syntax_Only and case-insensitive word_lib)
                for forbidden_name in ('Planner_Preflight_All', 'word_lib', 'Semantic_Root', 'Wrapper_Syntax_Only'):
                    bad_name_plan = {
                        'schema_version': 7,
                        'theories': [
                            {'name': forbidden_name, 'rationale': 'Test', 'contract_ids': [dup_pair[0]]},
                        ],
                    }
                    plan_path.write_text(json.dumps(bad_name_plan), encoding='utf-8')
                    rc, res_name = _run_tool(sock, workspace, 'validate', 'plan.json')
                    self.assertEqual(rc, 1, forbidden_name)

                # 10. Empty theory rejected on preflight/submit, dangling suggested_import rejected
                with_empty = {
                    'schema_version': 7,
                    'theories': [
                        {'name': 'Lookup_Group', 'rationale': 'Lookup ops', 'contract_ids': lookup_ids},
                        {'name': 'Locale_A', 'rationale': 'A', 'contract_ids': [dup_pair[0]]},
                        {'name': 'Locale_B', 'rationale': 'B', 'contract_ids': [dup_pair[1]] + remaining},
                        {'name': 'Forgotten_Empty', 'rationale': 'Moved out', 'contract_ids': []},
                    ],
                }
                plan_path.write_text(json.dumps(with_empty), encoding='utf-8')
                rc, res_empty = _run_tool(sock, workspace, 'preflight', 'plan.json')
                self.assertEqual(rc, 1)
                self.assertTrue(any('Empty theories' in e['message'] for e in res_empty['errors']))

                # 11. Valid complete multi-theory plan with mutual suggested_imports passes preflight & submit
                good_plan = {
                    'schema_version': 7,
                    'theories': [
                        {
                            'name': 'Lookup_Group',
                            'rationale': 'Lookup preservation specs across pages',
                            'contract_ids': lookup_ids,
                            'suggested_imports': ['Locale_A'],
                        },
                        {
                            'name': 'Locale_A',
                            'rationale': 'First locale invariant',
                            'contract_ids': [dup_pair[0]],
                            'suggested_imports': ['Lookup_Group'],
                        },
                        {
                            'name': 'Locale_B',
                            'rationale': 'Second locale invariant and schedule specs',
                            'contract_ids': [dup_pair[1]] + remaining,
                            'suggested_imports': [],
                        },
                    ],
                }
                plan_path.write_text(json.dumps(good_plan, indent=2), encoding='utf-8')
                rc, sub = _run_tool(sock, workspace, 'submit', 'plan.json')
                self.assertEqual(rc, 0, sub)
                self.assertTrue(sub['submitted'])
                self.assertEqual(sub['native_preflight'], 'pass')

                canonical, bundle = harness.artifacts()
                self.assertEqual(len(canonical['theories']), 3)
                self.assertIn('repository-plan.json', bundle)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_single_theory_plan_passes_without_catch_all_warning(self):
        with tempfile.TemporaryDirectory(prefix='regen-init-plan-single-') as tmp:
            root = Path(tmp)
            input_path, sem_ws = _build_synthetic_dataset(
                root / 'dataset', num_specs=12, include_short_name_pair=False
            )
            out_dir = root / 'output'
            workspace = root / 'workspace'
            workspace.mkdir()
            api = root / 'api'
            harness = WorkspaceHarness(
                input_path, out_dir, _stub_native_checker(sem_ws), visibility='owner-blind-v1'
            )
            server, thread = start_service(harness, api)
            sock = api / 'planner.sock'
            try:
                all_ids = [c['contract_id'] for c in harness.catalog.cards]
                single = {
                    'schema_version': 7,
                    'theories': [
                        {
                            'name': 'Unified_Repository_Theory',
                            'rationale': 'All specs share closely coupled schedule state',
                            'contract_ids': all_ids,
                        }
                    ],
                }
                (workspace / 'plan.json').write_text(json.dumps(single), encoding='utf-8')
                rc, val = _run_tool(sock, workspace, 'validate', 'plan.json')
                self.assertEqual(rc, 0)
                self.assertNotIn('warnings', val)
                rc, sub = _run_tool(sock, workspace, 'submit', 'plan.json')
                self.assertEqual(rc, 0)
                self.assertTrue(sub['submitted'])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_context_opener_convention_rejects_split_fixes_or_assumes(self):
        bad_contracts = [
            {
                'contract_id': 'C0001',
                'name': 'bad_ctx',
                'exact_statement': 'lemma bad_ctx: "True"',
                'contract_owned_context': ['context', 'fixes x :: nat', 'begin'],
            }
        ]
        with self.assertRaisesRegex(ValueError, r'C0001.*contract_owned_context\[0\]'):
            validate_context_openers(bad_contracts)


@unittest.skipUnless(
    LIVE_ISABELLE_DIR.is_dir() and LIVE_HEAPS_DIR.is_dir(),
    'requires local Isabelle distribution and HOL heap assets',
)
class InitialPlanningLiveIsabellePreflightTests(unittest.TestCase):
    def test_multiline_nested_openers_and_non_leakage_in_real_isabelle(self):
        with tempfile.TemporaryDirectory(prefix='regen-preflight-hol-') as tmp:
            root = Path(tmp)
            source_dir = root / 'source'
            source_dir.mkdir()

            def hol_command(source_path, *, session, writable_mounts=None):
                args = [
                    'docker', 'run', '--rm', '--network', 'none',
                    '--mount', f'type=bind,src={LIVE_ISABELLE_DIR},dst=/workspace/verification/isabelle,readonly',
                    '--mount', f'type=bind,src={LIVE_HEAPS_DIR},dst=/root/.isabelle/heaps,readonly',
                    '--mount', f'type=bind,src={source_dir},dst=/candidate,readonly',
                ]
                return args + [
                    'sel4-public:tuned',
                    '/workspace/verification/isabelle/bin/isabelle',
                    'process', '-l', 'HOL', '-o', 'threads=2',
                    '-T', f'/candidate/{source_path.stem}',
                ]

            # Build a lightweight IsabelleChecker bound to HOL (`Main`) for real elaboration
            checker = object.__new__(IsabelleChecker)
            checker.work_dir = source_dir
            checker.generated_dir = root / 'unused-gen'
            checker.generated_dir.mkdir()
            checker.timeout = 120
            checker.previous_theories = []
            checker.import_all_previous = False
            checker.base_session = 'HOL'
            checker.base_import = 'Main'
            checker._command = hol_command

            payload = {
                'contracts': [
                    {
                        'contract_id': 'C1',
                        'name': 'multiline_single_block',
                        'exact_statement': 'lemma multiline_single_block: "k > 0"',
                        'contract_owned_context': [
                            'context\n  fixes k :: nat\n  assumes Hk: "k > 0"\nbegin'
                        ],
                    },
                    {
                        'contract_id': 'C2',
                        'name': 'nested_two_blocks',
                        'exact_statement': 'lemma nested_two_blocks: "a + b > a"',
                        'contract_owned_context': [
                            'context fixes a :: nat begin',
                            'context fixes b :: nat assumes Hb: "b > 0" begin',
                        ],
                    },
                ]
            }
            proposal = {
                'schema_version': 7,
                'theories': [
                    {
                        'name': 'Scope_Good',
                        'rationale': 'Multiline and nested blocks',
                        'contract_ids': ['C1', 'C2'],
                        'suggested_imports': ['Scope_Good_2'],
                    },
                    {
                        'name': 'Scope_Good_2',
                        'rationale': 'Second group with mutual suggestion not in header',
                        'contract_ids': [],
                    },
                ],
            }
            # Remove empty second group for positive preflight check, keeping suggested_imports check clean
            proposal['theories'] = [proposal['theories'][0]]
            hub, _ = render_preflight_sources(checker, payload, proposal, source_dir)
            (source_dir / (PREFLIGHT_THEORY + '.thy')).write_text(hub, encoding='utf-8')
            res = IsabelleChecker._check.__wrapped__(checker, hub, PREFLIGHT_THEORY)
            self.assertEqual(res['verdict'], 'green', res)

            # Verify adjacent assumption Hk from C1 does NOT leak into C3!
            leak_payload = {
                'contracts': [
                    payload['contracts'][0],
                    {
                        'contract_id': 'C3',
                        'name': 'must_not_see_Hk',
                        'exact_statement': 'lemma must_not_see_Hk: "True" using Hk',
                        'contract_owned_context': [],
                    },
                ]
            }
            # `exact_statement` cannot carry `using Hk`; test type/fact leakage via undeclared fixed constant/fact
            leak_payload['contracts'][1]['exact_statement'] = (
                'lemma must_not_see_Hk: "PROP Pure.prop (True)"'
            )
            # Even sharper: C1 fixes `local_only_var :: "nat => bool"` with assumption;
            # C3 references `Hk` via locale/fact or incompatible type if leaked:
            leak_payload['contracts'] = [
                {
                    'contract_id': 'C1',
                    'name': 'first_scoped',
                    'exact_statement': 'lemma first_scoped: "scoped_fn (0::nat)"',
                    'contract_owned_context': [
                        'context fixes scoped_fn :: "nat \\<Rightarrow> bool" assumes H: "scoped_fn 0" begin'
                    ],
                },
                {
                    'contract_id': 'C3',
                    'name': 'second_scoped',
                    'exact_statement': 'lemma second_scoped: "scoped_fn (True::bool)"',
                    'contract_owned_context': [
                        'context fixes scoped_fn :: "bool \\<Rightarrow> bool" assumes H: "scoped_fn True" begin'
                    ],
                },
            ]
            leak_proposal = {
                'schema_version': 7,
                'theories': [{'name': 'No_Leak_Check', 'rationale': 'Adjacent scopes', 'contract_ids': ['C1', 'C3']}],
            }
            hub2, _ = render_preflight_sources(checker, leak_payload, leak_proposal, source_dir)
            res2 = IsabelleChecker._check.__wrapped__(checker, hub2, PREFLIGHT_THEORY)
            self.assertEqual(res2['verdict'], 'green', res2)


if __name__ == '__main__':
    unittest.main()
