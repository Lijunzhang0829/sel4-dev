"""Repository Proof Library engine: dual-SQLite views, v4 typed ranking, visibility,
idempotent crash reconciliation, fixed-window incremental recall, and L5 metrics accounting.
"""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from uuid import uuid4

from regen import removesuffix
from regen.checker._runtime_io import digest
from regen.checker.seal_evidence import _checkpoint_theory_name, validate_seal
from regen.infrastructure.incremental_log import read_artifact
from regen.library.features import (
    collapse_preview,
    encoded_fts_tokens,
    extract_isar_subgoals,
    extract_tokens,
    structural_similarity,
    syntax_signature,
)
from regen.library.schema import (
    FAILURE_CLASSES,
    POLICIES,
    RUNTIME_SCHEMA_SQL,
    connect_runtime_db,
)
from regen.library.visibility import compute_generated_usage


def _proof_loc(text: str) -> int:
    """Count non-empty, non-comment proof script lines."""
    if not isinstance(text, str):
        return 0
    count = 0
    for line in text.splitlines():
        s = line.strip()
        if not s or (s.startswith('(*') and s.endswith('*)')):
            continue
        count += 1
    return count


class ProofLibrary:
    """Shared Repository Proof Library backed by frozen foundation SQLite + WAL runtime SQLite."""

    def __init__(self, runtime_db_path: Path, *, campaign_id: str = 'run-v4',
                 foundation_db_path: Path | None = None,
                 foundation_index_dir: Path | None = None,
                 env_version: str = 'isabelle2024-v4'):
        self.runtime_db_path = Path(runtime_db_path).resolve()
        self.runtime_db_path.parent.mkdir(parents=True, exist_ok=True)
        self.campaign_id = campaign_id
        self.foundation_db_path = Path(foundation_db_path).resolve() if foundation_db_path else None
        self.foundation_index_dir = (
            Path(foundation_index_dir).resolve()
            if foundation_index_dir is not None
            else (Path(tempfile.gettempdir()) / 'regen-foundation-fts-v4')
        )
        self.env_version = env_version
        self._write_lock = threading.RLock()
        self._foundation_meta_cache = None  # cached (has_premise_search, digest_col, index_path)
        self._workspaces = {}  # theory_id -> TheoryWorkspace (for live import graph & reconciliation)

        with closing(connect_runtime_db(self.runtime_db_path)) as conn:
            conn.executescript(RUNTIME_SCHEMA_SQL)

    def attach_workspace(self, workspace):
        """Wire a TheoryWorkspace's lock-free commit & adaptation hooks to this Library."""
        self._workspaces[workspace.theory_id] = workspace
        workspace.commit_notifier = self.index_local_commit
        workspace.adaptation_notifier = self.record_adaptation_attempt
        return workspace

    def _current_import_graph(self) -> dict[str, set[str]]:
        """Build live certified import graph {consumer_theory: {provider_theory, ...}} in O(1) memory."""
        graph = {}
        for tid, ws in list(self._workspaces.items()):
            if hasattr(ws, 'bound_provider_theories'):
                graph[tid] = set(ws.bound_provider_theories())
            else:
                state = ws.journal.replay(repair=False) or {}
                graph[tid] = {
                    b['theory']
                    for b in state.get('context_provider_bindings', ())
                    if isinstance(b, dict) and b.get('theory')
                }
        return graph

    def _begin_immediate(self, conn: sqlite3.Connection):
        conn.execute('BEGIN IMMEDIATE;')

    def _register_event(self, conn: sqlite3.Connection, *, event_key: str,
                        payload_sha256: str, event_kind: str, theory_id: str,
                        artifact_id: str) -> tuple[int, bool]:
        """Monotonic idempotent event registration with payload conflict detection (L4)."""
        row = conn.execute(
            'SELECT seq, payload_sha256 FROM library_events WHERE event_key = ?',
            (event_key,),
        ).fetchone()
        if row is not None:
            if row['payload_sha256'] != payload_sha256:
                raise ValueError(
                    f'Conflicting payload for existing library event_key={event_key}: '
                    f'{row["payload_sha256"]} != {payload_sha256}'
                )
            return int(row['seq']), False
        cur = conn.execute(
            'INSERT INTO library_events(event_key, payload_sha256, event_kind, theory_id, artifact_id, created_at) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (event_key, payload_sha256, event_kind, theory_id, artifact_id, time.time()),
        )
        return int(cur.lastrowid), True

    # ------------------------------------------------------------------
    # Ingestion & Certified Export Indexing
    # ------------------------------------------------------------------

    def index_local_commit(self, commit_ref: dict) -> dict:
        """Idempotently ingest an accepted Local GREEN commit directly from immutable ProofCommits."""
        required = {'theory_id', 'commit_id', 'sequence', 'entry_id', 'proof_revision_id', 'acceptance_dir'}
        if not isinstance(commit_ref, dict) or not required <= set(commit_ref):
            raise ValueError('commit_ref missing required immutable journal fields')

        theory_id = commit_ref['theory_id']
        commit_id = commit_ref['commit_id']
        seq_num = int(commit_ref['sequence'])
        entry_id = commit_ref['entry_id']
        proof_rev = commit_ref['proof_revision_id']
        acc_dir = Path(commit_ref['acceptance_dir']).resolve()
        commit_path = acc_dir / 'commits' / f'{seq_num:06d}.json'
        record = read_artifact(commit_path)
        if record.get('commit_id') != commit_id or record.get('event') != 'document':
            raise ValueError(f'Immutable journal commit mismatch at {commit_path}')

        with self._write_lock, closing(connect_runtime_db(self.runtime_db_path)) as conn, conn:
            self._begin_immediate(conn)
            result = self._index_entry(conn, record, commit_ref, record['evidence'])
            if result['inserted'] and conn.execute(
                    'SELECT 1 FROM import_heads WHERE theory_id=? AND revision>?',
                    (theory_id, record['state'].get('context_revision', 0))).fetchone():
                self._prune_fts(conn, theory_id)
            return result

    def retire_theory(self, theory_id):
        with self._write_lock, closing(connect_runtime_db(self.runtime_db_path)) as conn, conn:
            self._begin_immediate(conn)
            conn.execute('INSERT OR IGNORE INTO retired_theories VALUES (?)', (theory_id,))
            self._prune_fts(conn, theory_id)

    @staticmethod
    def _prune_fts(conn, theory_id):
        conn.execute('''DELETE FROM artifact_fts WHERE artifact_id IN (
            SELECT a.artifact_id FROM artifacts a WHERE a.theory_id=?
            AND NOT EXISTS (SELECT 1 FROM live_artifacts l WHERE l.artifact_id=a.artifact_id)
        )''', (theory_id,))

    def index_import_revision(self, revision_ref):
        directory = Path(revision_ref['acceptance_dir'])
        record = read_artifact(directory / 'commits' / f"{revision_ref['sequence']:06d}.json")
        if record['event'] != 'import_revision' or record['commit_id'] != revision_ref['commit_id']:
            raise ValueError('Import revision journal mismatch')
        theory = record['binding']['theory']
        state = record['state']
        revision = state['context_revision']
        with self._write_lock, closing(connect_runtime_db(self.runtime_db_path)) as conn, conn:
            self._begin_immediate(conn)
            head = conn.execute('SELECT revision FROM import_heads WHERE theory_id=?', (theory,)).fetchone()
            if head and head[0] >= revision:
                return
            conn.execute('INSERT OR IGNORE INTO rechecked_commits VALUES (?)', (record['commit_id'],))
            for key in state['accepted_order']:
                ev = record['evidence']['rechecks'][key]
                ref = dict(revision_ref, theory_id=theory, entry_id=key, proof_revision_id=ev['proof_revision_id'])
                self._index_entry(conn, record, ref, ev)
                conn.execute('UPDATE generalization_lineage SET accepted_revision_id=? '
                             'WHERE theory_id=? AND helper_id=?', (ev['proof_revision_id'], theory, key))
            conn.execute('INSERT OR REPLACE INTO import_heads VALUES (?, ?)', (theory, revision))
            self._prune_fts(conn, theory)
            conn.execute('''UPDATE generalization_lineage SET verified_generalization=EXISTS (
                SELECT 1 FROM consumption_feedback f JOIN live_artifacts c
                ON c.proof_revision_id=f.consumer_revision_id WHERE f.kind='native_theorem_used'
                AND f.source_revision_id=generalization_lineage.accepted_revision_id)''')

    def _index_entry(self, conn, record, commit_ref, evidence):
        theory_id = commit_ref['theory_id']
        commit_id = record['commit_id']
        seq_num = record['sequence']
        entry_id = commit_ref['entry_id']
        proof_rev = commit_ref['proof_revision_id']
        acc_dir = Path(commit_ref['acceptance_dir']).resolve()
        state = record['state']

        nodes_by_id = {n['id']: n for n in state['graph']['nodes']}
        if entry_id not in nodes_by_id or entry_id not in state.get('proofs', {}):
            raise ValueError(f'Entry {entry_id} is not an accepted GREEN proof in commit {commit_id}')

        node = nodes_by_id[entry_id]
        proof_body = state['proofs'][entry_id]
        proof_sha = digest(proof_body)
        context_list = list(node.get('context', []))
        context_rev = int(state.get('context_revision', 0))
        provider_bindings = list(state.get('context_provider_bindings', []))
        adapted_from = list(evidence.get('adapted_from') or commit_ref.get('adapted_from') or [])
        lineage = evidence.get('helper_lineage')
        intended_consumers = list(evidence.get('intended_consumers') or [])

        check = evidence.get('check') or {}
        fact_sigs = (check.get('fact_signatures') or {}).get(node['name'])
        if fact_sigs and fact_sigs.get('thms'):
            thm0 = fact_sigs['thms'][0]
            all_consts = sorted({c for t in fact_sigs['thms'] for c in t.get('consts', ())})
            all_types = sorted({ty for t in fact_sigs['thms'] for ty in t.get('types', ())})
            sig = {
                'feature_source': thm0.get('feature_source', 'isabelle_elaborated_v4'),
                'prop_digest': thm0['prop_digest'],
                'concl_head': thm0['concl_head'],
                'prem_count': int(thm0['prem_count']),
                'consts': all_consts,
                'types': all_types,
            }
            typed_term_ref = f'{commit_id}:{entry_id}:v4'
        else:
            sig = syntax_signature(node['statement'], context_list)
            typed_term_ref = None

        dep_info = (check.get('fact_dependencies') or {}).get(node['name']) or {}
        raw_deps = list(dep_info.get('dependencies') or [])

        artifact_id = f'art:{theory_id}:{entry_id}:{proof_rev.split(":", 1)[-1][:12]}'
        entry_kind = 'accepted_contract' if node['role'] == 'contract' else 'accepted_helper'
        event_key = f'local_commit:{theory_id}:{commit_id}:{entry_id}'
        payload_sha = digest({
            'theory_id': theory_id,
            'commit_id': commit_id,
            'entry_id': entry_id,
            'proof_revision_id': proof_rev,
            'statement': node['statement'],
            'proof_sha256': proof_sha,
        })

        isar_clauses = extract_isar_subgoals(proof_body)

        lib_seq, inserted = self._register_event(
            conn,
            event_key=event_key,
            payload_sha256=payload_sha,
            event_kind='local_commit',
            theory_id=theory_id,
            artifact_id=artifact_id,
        )
        if not inserted:
            return {'artifact_id': artifact_id, 'seq': lib_seq, 'inserted': False}

        now = time.time()
        conn.execute(
            '''INSERT INTO artifacts(
                artifact_id, seq, campaign_id, theory_id, entry_id, entry_kind, entry_role,
                name, statement, context_json, context_revision, commit_id, commit_sequence,
                acceptance_dir, evidence_path, proof_revision_id, proof_sha256,
                parent_artifact_id, line_start, line_end, feature_source, prop_digest,
                concl_head, prem_count, consts_json, types_json, typed_term_ref,
                env_version, local_deps_json, lineage_json, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (
                artifact_id, lib_seq, self.campaign_id, theory_id, entry_id, entry_kind, node['role'],
                node['name'], node['statement'], json.dumps(context_list), context_rev,
                commit_id, seq_num, str(acc_dir), commit_ref.get('evidence_path'),
                proof_rev, proof_sha, None, None, None, sig['feature_source'],
                sig['prop_digest'], sig['concl_head'], sig['prem_count'],
                json.dumps(sig['consts']), json.dumps(sig['types']),
                typed_term_ref, self.env_version, json.dumps(raw_deps),
                json.dumps(lineage) if lineage else None, now,
            ),
        )
        conn.execute(
            'INSERT INTO artifact_fts(artifact_id, name_tokens, statement_tokens, context_tokens, const_tokens) '
            'VALUES (?, ?, ?, ?, ?)',
            (
                artifact_id,
                encoded_fts_tokens(node['name']),
                encoded_fts_tokens(node['statement']),
                encoded_fts_tokens('\n'.join(context_list)),
                encoded_fts_tokens(' '.join(sig['consts'])),
            ),
        )

        # Index explicit Isar `have` / `show` subgoals linked back to this parent artifact
        for idx, clause in enumerate(isar_clauses):
            sub_id = f'{artifact_id}:sub{idx}'
            sub_sig = syntax_signature(clause['statement'], context_list)
            conn.execute(
                '''INSERT INTO artifacts(
                    artifact_id, seq, campaign_id, theory_id, entry_id, entry_kind, entry_role,
                    name, statement, context_json, context_revision, commit_id, commit_sequence,
                    acceptance_dir, evidence_path, proof_revision_id, proof_sha256,
                    parent_artifact_id, line_start, line_end, feature_source, prop_digest,
                    concl_head, prem_count, consts_json, types_json, typed_term_ref,
                    env_version, local_deps_json, lineage_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (
                    sub_id, lib_seq, self.campaign_id, theory_id, entry_id, 'isar_subgoal', 'subgoal',
                    clause['label'] or f'{node["name"]}_step_{idx + 1}',
                    clause['statement'], json.dumps(context_list), context_rev,
                    commit_id, seq_num, str(acc_dir), commit_ref.get('evidence_path'),
                    proof_rev, proof_sha, artifact_id, clause['line_start'], clause['line_end'],
                    'syntax_only', sub_sig['prop_digest'], sub_sig['concl_head'],
                    sub_sig['prem_count'], json.dumps(sub_sig['consts']), json.dumps(sub_sig['types']),
                    None, self.env_version, '[]', None, now,
                ),
            )
            conn.execute(
                'INSERT INTO artifact_fts(artifact_id, name_tokens, statement_tokens, context_tokens, const_tokens) '
                'VALUES (?, ?, ?, ?, ?)',
                (
                    sub_id,
                    encoded_fts_tokens(clause['label'] or node['name']),
                    encoded_fts_tokens(clause['proposition']),
                    encoded_fts_tokens('\n'.join(context_list)),
                    encoded_fts_tokens(' '.join(sub_sig['consts'])),
                ),
            )

        # Update or register generalization lineage if applicable
        if node['role'] != 'contract' and lineage:
            self._upsert_lineage_on_accept(
                conn,
                seq=lib_seq,
                theory_id=theory_id,
                helper_id=entry_id,
                helper_name=node['name'],
                lineage=lineage,
                intended_consumers=intended_consumers,
                accepted_revision_id=proof_rev,
            )
        elif node['role'] != 'contract':
            conn.execute(
                'UPDATE generalization_lineage SET accepted_revision_id = ? '
                'WHERE theory_id = ? AND helper_id = ? AND accepted_revision_id IS NULL',
                (proof_rev, theory_id, entry_id),
            )

        # Record successful adaptations if draft carried explicit `adapted_from`
        for src_ref in adapted_from:
            src_art = conn.execute(
                'SELECT artifact_id, theory_id, entry_id, proof_revision_id FROM artifacts WHERE artifact_id = ?',
                (src_ref,),
            ).fetchone()
            fb_id = 'fb:adapt_ok:' + digest({'src': src_ref, 'consumer_rev': proof_rev})[:24]
            conn.execute(
                '''INSERT OR IGNORE INTO consumption_feedback(
                    feedback_id, kind, source_artifact_id, source_theory, source_entry_id,
                    source_revision_id, consumer_theory, consumer_entry_id, consumer_revision_id,
                    seal_id, exported_canonical_name, fact_index, task_id, chars_delivered,
                    meta_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (
                    fb_id, 'adaptation_succeeded', src_ref,
                    src_art['theory_id'] if src_art else None,
                    src_art['entry_id'] if src_art else None,
                    src_art['proof_revision_id'] if src_art else None,
                    theory_id, entry_id, proof_rev, None, None, None,
                    (evidence.get('task_id')), 0, '{}', now,
                ),
            )

        # Attribute native theorem dependencies (intra-theory & certified cross-theory)
        theory_label = evidence.get('label') or ''
        self._attribute_commit_dependencies(
            conn,
            consumer_theory=theory_id,
            consumer_entry_id=entry_id,
            consumer_revision_id=proof_rev,
            commit_id=commit_id,
            theory_label=theory_label,
            state=state,
            provider_bindings=provider_bindings,
            raw_deps=raw_deps,
            now=now,
        )
        return {'artifact_id': artifact_id, 'seq': lib_seq, 'inserted': True}

    def _upsert_lineage_on_accept(self, conn, *, seq, theory_id, helper_id, helper_name,
                                  lineage: dict, intended_consumers: list, accepted_revision_id: str):
        src_hid = lineage.get('helper_id') or lineage.get('source_helper_id')
        src_art = None
        if src_hid:
            row = conn.execute(
                'SELECT artifact_id FROM artifacts WHERE theory_id = ? AND entry_id = ? '
                'AND entry_kind = "accepted_helper" ORDER BY seq DESC LIMIT 1',
                (theory_id, src_hid),
            ).fetchone()
            if row:
                src_art = row['artifact_id']
        cand_id = f'gencand:{theory_id}:{helper_id}'
        existing = conn.execute(
            'SELECT candidate_id FROM generalization_lineage WHERE candidate_id = ?',
            (cand_id,),
        ).fetchone()
        if existing:
            conn.execute(
                'UPDATE generalization_lineage SET accepted_revision_id = ? WHERE candidate_id = ?',
                (accepted_revision_id, cand_id),
            )
        else:
            conn.execute(
                '''INSERT INTO generalization_lineage(
                    candidate_id, seq, theory_id, helper_id, helper_name, source_helper_id,
                    source_artifact_id, parameterized_json, retained_assumptions_json,
                    intended_consumers_json, accepted_revision_id, verified_generalization
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,0)''',
                (
                    cand_id, seq, theory_id, helper_id, helper_name, src_hid, src_art,
                    json.dumps(lineage), json.dumps(lineage.get('retained_assumptions', [])),
                    json.dumps(intended_consumers), accepted_revision_id,
                ),
            )

    def register_generalization_candidate(self, *, theory_id: str, helper_id: str,
                                          helper_name: str, statement: str,
                                          context: list[str] | None = None,
                                          source_helper_id: str | None = None,
                                          parameterized: dict | str | None = None,
                                          retained_assumptions: list[str] | None = None,
                                          intended_consumers: list[str] | None = None) -> dict:
        """Register an unproved generalization candidate (`syntax_only`, never Local GREEN)."""
        ctx_list = list(context or [])
        sig = syntax_signature(statement, ctx_list)
        artifact_id = f'art:cand:{theory_id}:{helper_id}:{digest(statement)[:10]}'
        cand_id = f'gencand:{theory_id}:{helper_id}'
        payload = {
            'theory_id': theory_id,
            'helper_id': helper_id,
            'helper_name': helper_name,
            'statement': statement,
            'context': ctx_list,
            'source_helper_id': source_helper_id,
            'parameterized': parameterized,
            'retained_assumptions': list(retained_assumptions or []),
            'intended_consumers': list(intended_consumers or []),
        }
        event_key = f'gen_candidate:{theory_id}:{helper_id}:{digest(statement)[:16]}'
        payload_sha = digest(payload)

        with self._write_lock, closing(connect_runtime_db(self.runtime_db_path)) as conn:
            self._begin_immediate(conn)
            try:
                if conn.execute('SELECT 1 FROM retired_theories WHERE theory_id=?', (theory_id,)).fetchone():
                    raise ValueError('Cannot register a candidate for a retired Theory')
                lib_seq, inserted = self._register_event(
                    conn,
                    event_key=event_key,
                    payload_sha256=payload_sha,
                    event_kind='generalization_candidate',
                    theory_id=theory_id,
                    artifact_id=artifact_id,
                )
                if not inserted:
                    conn.execute('COMMIT;')
                    return {'artifact_id': artifact_id, 'candidate_id': cand_id, 'seq': lib_seq, 'inserted': False}

                src_art = None
                if source_helper_id:
                    row = conn.execute(
                        'SELECT artifact_id FROM artifacts WHERE theory_id = ? AND entry_id = ? '
                        'AND entry_kind = "accepted_helper" ORDER BY seq DESC LIMIT 1',
                        (theory_id, source_helper_id),
                    ).fetchone()
                    if row:
                        src_art = row['artifact_id']

                now = time.time()
                conn.execute(
                    '''INSERT INTO artifacts(
                        artifact_id, seq, campaign_id, theory_id, entry_id, entry_kind, entry_role,
                        name, statement, context_json, context_revision, commit_id, commit_sequence,
                        acceptance_dir, evidence_path, proof_revision_id, proof_sha256,
                        parent_artifact_id, line_start, line_end, feature_source, prop_digest,
                        concl_head, prem_count, consts_json, types_json, typed_term_ref,
                        env_version, local_deps_json, lineage_json, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (
                        artifact_id, lib_seq, self.campaign_id, theory_id, helper_id,
                        'generalization_candidate', 'helper', helper_name, statement,
                        json.dumps(ctx_list), 0, None, None, None, None, None, None,
                        src_art, None, None, 'syntax_only', sig['prop_digest'], sig['concl_head'],
                        sig['prem_count'], json.dumps(sig['consts']), json.dumps(sig['types']),
                        None, self.env_version, '[]', json.dumps(payload), now,
                    ),
                )
                conn.execute(
                    'INSERT INTO artifact_fts(artifact_id, name_tokens, statement_tokens, context_tokens, const_tokens) '
                    'VALUES (?, ?, ?, ?, ?)',
                    (
                        artifact_id,
                        encoded_fts_tokens(helper_name),
                        encoded_fts_tokens(statement),
                        encoded_fts_tokens('\n'.join(ctx_list)),
                        encoded_fts_tokens(' '.join(sig['consts'])),
                    ),
                )
                conn.execute(
                    '''INSERT OR REPLACE INTO generalization_lineage(
                        candidate_id, seq, theory_id, helper_id, helper_name, source_helper_id,
                        source_artifact_id, parameterized_json, retained_assumptions_json,
                        intended_consumers_json, accepted_revision_id, verified_generalization
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,NULL,0)''',
                    (
                        cand_id, lib_seq, theory_id, helper_id, helper_name, source_helper_id,
                        src_art, json.dumps(parameterized), json.dumps(list(retained_assumptions or [])),
                        json.dumps(list(intended_consumers or [])),
                    ),
                )
                conn.execute('COMMIT;')
                return {'artifact_id': artifact_id, 'candidate_id': cand_id, 'seq': lib_seq, 'inserted': True}
            except BaseException:
                conn.execute('ROLLBACK;')
                raise

    def _attribute_commit_dependencies(self, conn: sqlite3.Connection, *, consumer_theory: str,
                                       consumer_entry_id: str, consumer_revision_id: str,
                                       commit_id: str, theory_label: str, state: dict,
                                       provider_bindings: list[dict], raw_deps: list[dict],
                                       now: float):
        if not raw_deps:
            return
        # 1. Intra-theory exact prefix resolution (local helper/contract in same Theory commit)
        local_helpers_by_name = {}
        for n in state['graph']['nodes']:
            nid = n['id']
            if nid != consumer_entry_id and nid in state.get('proofs', {}):
                local_helpers_by_name[n['name']] = n

        bound_seals = [b['seal_id'] for b in provider_bindings if isinstance(b, dict) and b.get('seal_id')]

        for dep in raw_deps:
            cname = dep['canonical_name']
            fidx = int(dep['fact_index'])

            # Check intra-theory match ONLY when canonical_name starts with this Batch_Check label!
            matched_local = None
            if theory_label and cname.startswith(theory_label + '.'):
                short = cname.rsplit('.', 1)[-1]
                cand_node = local_helpers_by_name.get(short)
                if cand_node is not None:
                    row = conn.execute(
                        'SELECT artifact_id, proof_revision_id FROM artifacts '
                        'WHERE theory_id = ? AND entry_id = ? AND entry_kind IN ("accepted_helper", "accepted_contract") '
                        'AND commit_sequence <= (SELECT commit_sequence FROM artifacts WHERE proof_revision_id = ? LIMIT 1) '
                        'ORDER BY seq DESC LIMIT 1',
                        (consumer_theory, cand_node['id'], consumer_revision_id),
                    ).fetchone()
                    if row is not None:
                        matched_local = (cand_node, row['artifact_id'], row['proof_revision_id'])

            if matched_local is not None:
                cand_node, src_art_id, src_rev_id = matched_local
                self._record_native_use_edge(
                    conn,
                    source_artifact_id=src_art_id,
                    source_theory=consumer_theory,
                    source_entry_id=cand_node['id'],
                    source_revision_id=src_rev_id,
                    consumer_theory=consumer_theory,
                    consumer_entry_id=consumer_entry_id,
                    consumer_revision_id=consumer_revision_id,
                    seal_id=None,
                    exported_canonical_name=cname,
                    fact_index=fidx,
                    now=now,
                )
                continue

            # 2. Cross-theory resolution STRICTLY via consumer's bound provider seal_ids (NO suffix guessing!)
            if bound_seals:
                placeholders = ','.join('?' for _ in bound_seals)
                rows = conn.execute(
                    f'''SELECT theory_id, entry_id, proof_revision_id, artifact_id, seal_id
                        FROM certified_exports
                        WHERE seal_id IN ({placeholders})
                          AND exported_canonical_name = ?
                          AND fact_index = ?''',
                    (*bound_seals, cname, fidx),
                ).fetchall()
                if len(rows) == 1:
                    r0 = rows[0]
                    self._record_native_use_edge(
                        conn,
                        source_artifact_id=r0['artifact_id'],
                        source_theory=r0['theory_id'],
                        source_entry_id=r0['entry_id'],
                        source_revision_id=r0['proof_revision_id'],
                        consumer_theory=consumer_theory,
                        consumer_entry_id=consumer_entry_id,
                        consumer_revision_id=consumer_revision_id,
                        seal_id=r0['seal_id'],
                        exported_canonical_name=cname,
                        fact_index=fidx,
                        now=now,
                    )
                    continue
                if len(rows) > 1:
                    # Ambiguous export match -> never guess! Retain unresolved.
                    pass

            # 3. If not a known foundation premise, retain in unresolved_dependencies for deferred export replay
            if not self._is_foundation_fact(cname, fidx) and bound_seals:
                dep_key = 'unres:' + digest({
                    'consumer_rev': consumer_revision_id,
                    'cname': cname,
                    'fidx': fidx,
                })[:24]
                conn.execute(
                    '''INSERT OR IGNORE INTO unresolved_dependencies(
                        dep_key, consumer_theory, consumer_entry_id, consumer_revision_id,
                        commit_id, provider_bindings_json, canonical_name, fact_index
                    ) VALUES (?,?,?,?,?,?,?,?)''',
                    (
                        dep_key, consumer_theory, consumer_entry_id, consumer_revision_id,
                        commit_id, json.dumps(provider_bindings), cname, fidx,
                    ),
                )

    def _record_native_use_edge(self, conn: sqlite3.Connection, *, source_artifact_id: str,
                                source_theory: str, source_entry_id: str, source_revision_id: str,
                                consumer_theory: str, consumer_entry_id: str, consumer_revision_id: str,
                                seal_id: str | None, exported_canonical_name: str,
                                fact_index: int, now: float):
        fb_id = 'fb:native_use:' + digest({
            'src_rev': source_revision_id,
            'dst_rev': consumer_revision_id,
        })[:24]
        conn.execute(
            '''INSERT OR IGNORE INTO consumption_feedback(
                feedback_id, kind, source_artifact_id, source_theory, source_entry_id,
                source_revision_id, consumer_theory, consumer_entry_id, consumer_revision_id,
                seal_id, exported_canonical_name, fact_index, task_id, chars_delivered,
                meta_json, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (
                fb_id, 'native_theorem_used', source_artifact_id, source_theory, source_entry_id,
                source_revision_id, consumer_theory, consumer_entry_id, consumer_revision_id,
                seal_id, exported_canonical_name, fact_index, None, 0,
                json.dumps({'intra_theory': source_theory == consumer_theory}), now,
            ),
        )
        # Flip verified_generalization = 1 ONLY when an accepted consumer natively uses this exact revision!
        conn.execute(
            'UPDATE generalization_lineage SET verified_generalization = 1 '
            'WHERE accepted_revision_id = ?',
            (source_revision_id,),
        )

    def _is_foundation_fact(self, canonical_name: str, fact_index: int) -> bool:
        if self.foundation_db_path is None or not self.foundation_db_path.is_file():
            return False
        with closing(sqlite3.connect(self.foundation_db_path.as_uri() + '?mode=ro', uri=True)) as fdb:
            row = fdb.execute(
                'SELECT 1 FROM premises WHERE declaration_name = ? AND fact_index = ? LIMIT 1',
                (canonical_name, fact_index),
            ).fetchone()
            return row is not None

    def index_certified_export(self, seal_ref: dict) -> dict:
        """Validate a real Isabelle seal certificate and index exact exported canonical names (L2)."""
        required = {'theory_id', 'commit_id', 'seal_id', 'sealed_state', 'seal_evidence'}
        if not isinstance(seal_ref, dict) or not required <= set(seal_ref):
            raise ValueError('seal_ref requires theory_id, commit_id, seal_id, sealed_state, seal_evidence')

        theory_id = seal_ref['theory_id']
        commit_id = seal_ref['commit_id']
        seal_id = seal_ref['seal_id']
        sealed_state = seal_ref['sealed_state']
        seal_evidence = seal_ref['seal_evidence']

        # Cryptographically & structurally validate the real Isabelle seal certificate!
        validate_seal(sealed_state, seal_evidence)
        if sealed_state.get('seal_id') != seal_id:
            raise ValueError('seal_ref seal_id mismatch with validated sealed_state')

        raw_slot_stem = removesuffix(sealed_state['graph']['file_slot'], '.thy')
        audit_theory_prefix = f'Complete_Audit_{raw_slot_stem}.'
        checkpoint_theory = _checkpoint_theory_name(sealed_state['graph']['file_slot'])
        import_name = f'Generated_Refine.{checkpoint_theory}'
        certs = seal_evidence['dependencies']['complete_theory_audit']['proof_dependencies']
        for node_id, cert in certs.items():
            if not cert.get('exported_facts'):
                raise ValueError(
                    f'Seal audit for {theory_id}:{node_id} lacks native EXPORTED_THM facts; '
                    'cannot guess exported canonical name'
                )

        event_key = f'certified_export:{theory_id}:{seal_id}'
        payload_sha = digest({
            'theory_id': theory_id,
            'commit_id': commit_id,
            'seal_id': seal_id,
            'source_hash': seal_evidence.get('source_hash'),
        })

        with self._write_lock, closing(connect_runtime_db(self.runtime_db_path)) as conn:
            self._begin_immediate(conn)
            try:
                lib_seq, inserted = self._register_event(
                    conn,
                    event_key=event_key,
                    payload_sha256=payload_sha,
                    event_kind='certified_export',
                    theory_id=theory_id,
                    artifact_id=seal_id,
                )
                if not inserted:
                    conn.execute('COMMIT;')
                    return {'seal_id': seal_id, 'seq': lib_seq, 'inserted': False}

                exported_count = 0
                if 'accepted_revisions' in seal_ref and set(seal_ref['accepted_revisions']) != set(certs):
                    raise ValueError('Seal revision coverage mismatch')
                for node_id, cert in certs.items():
                    pinned = seal_ref.get('accepted_revisions', {}).get(node_id)
                    art = conn.execute(
                        '''SELECT artifact_id, proof_revision_id
                           FROM artifacts
                           WHERE theory_id = ? AND entry_id = ?
                             AND entry_kind IN ('accepted_helper', 'accepted_contract')
                             AND (? IS NULL OR proof_revision_id = ?)
                           ORDER BY seq DESC LIMIT 1''',
                        (theory_id, node_id, pinned, pinned),
                    ).fetchone()
                    if art is None:
                        raise ValueError(
                            f'Cannot index certified export for {theory_id}:{node_id} before local commit is indexed'
                        )
                    for ef in cert['exported_facts']:
                        raw_cname = ef['canonical_name']
                        if raw_cname.startswith(audit_theory_prefix):
                            cname = f'{checkpoint_theory}.' + raw_cname[len(audit_theory_prefix):]
                        else:
                            cname = raw_cname
                        fidx = int(ef['fact_index'])
                        exp_id = 'exp:' + digest({'seal_id': seal_id, 'cname': cname, 'fidx': fidx})[:24]
                        conn.execute(
                            '''INSERT INTO certified_exports(
                                export_id, seq, campaign_id, theory_id, checkpoint_theory, import_name,
                                seal_id, commit_id, entry_id, proof_revision_id, artifact_id,
                                exported_canonical_name, fact_index, seal_path
                            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                            (
                                exp_id, lib_seq, self.campaign_id, theory_id, checkpoint_theory,
                                import_name, seal_id, commit_id, node_id, art['proof_revision_id'],
                                art['artifact_id'], cname, fidx, seal_ref.get('seal_path'),
                            ),
                        )
                        exported_count += 1

                # Re-evaluate any previously unresolved cross-theory dependencies bound to this seal_id!
                self._resolve_deferred_dependencies(conn, seal_id=seal_id)
                conn.execute('COMMIT;')
                return {
                    'seal_id': seal_id,
                    'seq': lib_seq,
                    'inserted': True,
                    'checkpoint_theory': checkpoint_theory,
                    'import_name': import_name,
                    'exported_fact_count': exported_count,
                }
            except BaseException:
                conn.execute('ROLLBACK;')
                raise

    def _resolve_deferred_dependencies(self, conn: sqlite3.Connection, *, seal_id: str):
        rows = conn.execute('SELECT * FROM unresolved_dependencies').fetchall()
        now = time.time()
        for row in rows:
            bindings = json.loads(row['provider_bindings_json'])
            bound_seals = [b['seal_id'] for b in bindings if isinstance(b, dict) and b.get('seal_id')]
            if seal_id not in bound_seals:
                continue
            placeholders = ','.join('?' for _ in bound_seals)
            matches = conn.execute(
                f'''SELECT theory_id, entry_id, proof_revision_id, artifact_id, seal_id
                    FROM certified_exports
                    WHERE seal_id IN ({placeholders})
                      AND exported_canonical_name = ?
                      AND fact_index = ?''',
                (*bound_seals, row['canonical_name'], row['fact_index']),
            ).fetchall()
            if len(matches) == 1:
                m0 = matches[0]
                self._record_native_use_edge(
                    conn,
                    source_artifact_id=m0['artifact_id'],
                    source_theory=m0['theory_id'],
                    source_entry_id=m0['entry_id'],
                    source_revision_id=m0['proof_revision_id'],
                    consumer_theory=row['consumer_theory'],
                    consumer_entry_id=row['consumer_entry_id'],
                    consumer_revision_id=row['consumer_revision_id'],
                    seal_id=m0['seal_id'],
                    exported_canonical_name=row['canonical_name'],
                    fact_index=int(row['fact_index']),
                    now=now,
                )
                conn.execute('DELETE FROM unresolved_dependencies WHERE dep_key = ?', (row['dep_key'],))

    def record_adaptation_attempt(self, attempt_event: dict) -> dict:
        """Record first native check submission of a draft explicitly bound to `adapted_from` (L1)."""
        refs = list(attempt_event.get('adapted_from') or [])
        if not refs:
            return {'recorded': 0}
        now = time.time()
        recorded = 0
        with self._write_lock, closing(connect_runtime_db(self.runtime_db_path)) as conn:
            self._begin_immediate(conn)
            try:
                for src_ref in refs:
                    src_art = conn.execute(
                        'SELECT theory_id, entry_id, proof_revision_id FROM artifacts WHERE artifact_id = ?',
                        (src_ref,),
                    ).fetchone()
                    fb_id = 'fb:adapt_try:' + digest({
                        'src': src_ref,
                        'consumer_theory': attempt_event['consumer_theory'],
                        'consumer_entry_id': attempt_event['consumer_entry_id'],
                        'proof_sha256': attempt_event['proof_sha256'],
                    })[:24]
                    cur = conn.execute(
                        '''INSERT OR IGNORE INTO consumption_feedback(
                            feedback_id, kind, source_artifact_id, source_theory, source_entry_id,
                            source_revision_id, consumer_theory, consumer_entry_id, consumer_revision_id,
                            seal_id, exported_canonical_name, fact_index, task_id, chars_delivered,
                            meta_json, created_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (
                            fb_id, 'adaptation_attempted', src_ref,
                            src_art['theory_id'] if src_art else None,
                            src_art['entry_id'] if src_art else None,
                            src_art['proof_revision_id'] if src_art else None,
                            attempt_event['consumer_theory'],
                            attempt_event['consumer_entry_id'],
                            None, None, None, None, attempt_event.get('task_id'), 0,
                            json.dumps({'proof_sha256': attempt_event['proof_sha256']}), now,
                        ),
                    )
                    recorded += cur.rowcount
                conn.execute('COMMIT;')
                return {'recorded': recorded}
            except BaseException:
                conn.execute('ROLLBACK;')
                raise

    def record_failure_experience(self, *, theory_id: str, entry_id: str,
                                  context_revision: int, imports: list[str],
                                  failure_class: str, residual_goals: list[str],
                                  diagnostic_summary: str, task_id: str | None = None,
                                  source_sha256: str | None = None) -> str:
        """P0 isolated failure experience record (never mixed into success recall!)."""
        if failure_class not in FAILURE_CLASSES:
            raise ValueError(f'failure_class must be one of {sorted(FAILURE_CLASSES)}')
        fid = 'fail:' + digest({
            'theory_id': theory_id,
            'entry_id': entry_id,
            'context_revision': context_revision,
            'failure_class': failure_class,
            'task_id': task_id,
            'source_sha256': source_sha256,
            'diagnostic_summary': diagnostic_summary[:200],
        })[:20]
        with self._write_lock, closing(connect_runtime_db(self.runtime_db_path)) as conn:
            self._begin_immediate(conn)
            try:
                conn.execute(
                    '''INSERT OR IGNORE INTO failure_experiences(
                        failure_id, theory_id, entry_id, context_revision, imports_json,
                        failure_class, residual_goals_json, diagnostic_summary, task_id,
                        source_sha256, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                    (
                        fid, theory_id, entry_id, int(context_revision), json.dumps(list(imports)),
                        failure_class, json.dumps(list(residual_goals)), diagnostic_summary[:1000],
                        task_id, source_sha256, time.time(),
                    ),
                )
                conn.execute('COMMIT;')
                return fid
            except BaseException:
                conn.execute('ROLLBACK;')
                raise

    def query_failures(self, *, theory_id: str | None = None, entry_id: str | None = None,
                       failure_class: str | None = None, limit: int = 10) -> list[dict]:
        clauses = []
        params = []
        if theory_id:
            clauses.append('theory_id = ?'); params.append(theory_id)
        if entry_id:
            clauses.append('entry_id = ?'); params.append(entry_id)
        if failure_class:
            clauses.append('failure_class = ?'); params.append(failure_class)
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        with closing(connect_runtime_db(self.runtime_db_path)) as conn:
            rows = conn.execute(
                f'SELECT * FROM failure_experiences {where} ORDER BY created_at DESC LIMIT ?',
                (*params, max(1, min(50, int(limit)))),
            ).fetchall()
            return [
                {
                    'failure_id': r['failure_id'],
                    'theory_id': r['theory_id'],
                    'entry_id': r['entry_id'],
                    'context_revision': r['context_revision'],
                    'failure_class': r['failure_class'],
                    'residual_goals': json.loads(r['residual_goals_json']),
                    'diagnostic_summary': r['diagnostic_summary'],
                    'task_id': r['task_id'],
                }
                for r in rows
            ]

    def reconcile_from_journals(self, workspaces: list, seal_records: list[dict] = ()) -> dict:
        """Crash recovery: replay authoritative ProofCommits chains and seal certificates idempotently (L4)."""
        replayed_commits = 0
        newly_indexed = 0
        for ws in workspaces:
            self._workspaces.setdefault(ws.theory_id, ws)
            # Validate full commit chain integrity first
            _ = ws.journal.replay(repair=False)
            acc_dir = (ws.root / 'acceptance').resolve()
            commits_dir = acc_dir / 'commits'
            if not commits_dir.is_dir():
                continue
            for path in sorted(commits_dir.glob('*.json')):
                record = read_artifact(path)
                if record['event'] == 'import_revision' and 'rechecks' in record['evidence']:
                    self.index_import_revision({'commit_id': record['commit_id'], 'sequence': record['sequence'],
                                                'acceptance_dir': str(acc_dir)})
                if record.get('event') != 'document':
                    continue
                ev = record.get('evidence') or {}
                state = record['state']
                entry_id = ev.get('committed_entry_id')
                if not entry_id:
                    # Fallback for legacy document commits: last newly added entry in accepted_order
                    entry_id = state['accepted_order'][-1] if state.get('accepted_order') else None
                if not entry_id or entry_id not in state.get('proofs', {}):
                    continue
                node = next(n for n in state['graph']['nodes'] if n['id'] == entry_id)
                rev_id = ev.get('proof_revision_id') or ('proof-rev:' + digest({
                    'theory': ws.theory_id,
                    'entry_id': entry_id,
                    'proof_body': state['proofs'][entry_id],
                    'context_revision': state.get('context_revision', 0),
                    'audit_sha256': (ev.get('check') or {}).get('audit_sha256'),
                })[:20])
                res = self.index_local_commit({
                    'campaign_id': ws.run_id,
                    'theory_id': ws.theory_id,
                    'commit_id': record['commit_id'],
                    'sequence': record['sequence'],
                    'entry_id': entry_id,
                    'entry_role': node['role'],
                    'name': node['name'],
                    'proof_revision_id': rev_id,
                    'context_revision': state.get('context_revision', 0),
                    'committed_imports': list(state.get('context_imports', [])),
                    'provider_bindings': list(state.get('context_provider_bindings', [])),
                    'acceptance_dir': str(acc_dir),
                    'adapted_from': list(ev.get('adapted_from') or []),
                })
                replayed_commits += 1
                if res['inserted']:
                    newly_indexed += 1

        newly_exported = 0
        for sref in seal_records:
            sres = self.index_certified_export(sref)
            if sres['inserted']:
                newly_exported += 1
        return {
            'replayed_commits': replayed_commits,
            'newly_indexed_commits': newly_indexed,
            'newly_indexed_exports': newly_exported,
        }

    # ------------------------------------------------------------------
    # Retrieval, Expansion, and Incremental Fixed-Window Recall
    # ------------------------------------------------------------------

    def _caller_context(self, caller_workspace, *, target_entry_id: str | None = None) -> dict:
        self._workspaces.setdefault(caller_workspace.theory_id, caller_workspace)
        return caller_workspace.library_caller_context(target_entry_id=target_entry_id)

    def _resolve_query_target(self, caller_workspace, caller_ctx: dict, *,
                              entry_id: str, observation_ref: dict | None,
                              candidate_statement: str | None) -> dict:
        if entry_id not in caller_ctx['entries_by_id']:
            raise ValueError(f'Unknown local entry_id in {caller_workspace.theory_id}: {entry_id}')
        entry = caller_ctx['entries_by_id'][entry_id]

        if candidate_statement is not None:
            if not isinstance(candidate_statement, str) or not candidate_statement.strip():
                raise ValueError('candidate_statement must be a non-empty string when provided')
            return {
                'query_source': 'candidate_helper_statement',
                'target_text': candidate_statement.strip(),
                'context': list(entry.get('context', [])),
                'signature': syntax_signature(candidate_statement.strip(), entry.get('context', [])),
            }

        if observation_ref is not None:
            req_fields = {'task_id', 'entry_id', 'segment', 'source_sha256', 'context_revision'}
            if not isinstance(observation_ref, dict) or not req_fields <= set(observation_ref):
                raise ValueError(
                    'observation_ref must bind task_id, entry_id, segment, source_sha256, and context_revision'
                )
            if observation_ref['entry_id'] != entry_id:
                raise ValueError('observation_ref.entry_id differs from queried entry_id')
            if int(observation_ref['context_revision']) != caller_ctx['context_revision']:
                raise ValueError('observation_ref.context_revision is stale relative to current Theory context')
            seg = int(observation_ref['segment'])
            raw_task_id = str(observation_ref['task_id'])
            if not raw_task_id or '/' in raw_task_id or '\\' in raw_task_id or '..' in raw_task_id:
                raise ValueError(f'Invalid observation_ref.task_id: {raw_task_id!r}')
            exec_root = caller_workspace.pool.executor.root.resolve()
            chk_path = (exec_root / raw_task_id / 'checks' / f'{seg:06d}' / 'check.json').resolve()
            if not chk_path.is_relative_to(exec_root):
                raise ValueError(f'Bound observation check evidence not found: {chk_path}')
            from regen.management.storage import read_check
            try:
                ev = read_check(exec_root, chk_path)
            except FileNotFoundError as exc:
                raise ValueError('Bound observation check evidence not found') from exc
            ind = ev.get('independent_entries') or {}
            if (ind.get('entry_id') != entry_id
                    or ind.get('requested_source_sha256') != observation_ref['source_sha256']):
                raise ValueError('observation_ref binding mismatch with persisted check evidence')
            check = ev.get('check') or {}
            pstate = check.get('native_proof_state_full') or {}
            goals = [g.strip() for g in (pstate.get('goals') or ()) if isinstance(g, str) and g.strip()]
            assms = [a.strip() for a in (pstate.get('local_assumptions') or ()) if isinstance(a, str) and a.strip()]
            if goals:
                residual_stmt = f'lemma residual_goal: "{goals[0]}"'
                merged_ctx = [*entry.get('context', []), *assms]
                return {
                    'query_source': 'bound_native_residual_state',
                    'target_text': '\n'.join([goals[0], *assms]),
                    'context': merged_ctx,
                    'signature': syntax_signature(residual_stmt, merged_ctx),
                    'residual_goal_count': len(goals),
                }
            diag = (check.get('diagnostic') or '')[:400]
            return {
                'query_source': 'fallback_entry_declaration_no_native_state',
                'target_text': entry['statement'] + '\n' + diag,
                'context': list(entry.get('context', [])),
                'signature': syntax_signature(entry['statement'], entry.get('context', [])),
            }

        return {
            'query_source': 'entry_declaration',
            'target_text': entry['statement'],
            'context': list(entry.get('context', [])),
            'signature': syntax_signature(entry['statement'], entry.get('context', [])),
        }

    def query(self, caller_workspace, *, entry_id: str, purpose: str = 'all',
              observation_ref: dict | None = None, candidate_statement: str | None = None,
              source_helper_id: str | None = None, page: int = 1, page_size: int = 8,
              policy: str = 'structured_library', native_rerank: bool = False, lease_epoch=None) -> dict:
        """Two-stage FTS5 + typed structural retrieval returning compact short cards (<80 tokens/card)."""
        if policy not in POLICIES:
            raise ValueError(f'policy must be one of {sorted(POLICIES)}')
        if purpose not in {'all', 'facts', 'experience', 'similar_helper', 'lineage', 'obstacles'}:
            raise ValueError('purpose must be all, facts, experience, similar_helper, lineage, or obstacles')
        if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 25:
            raise ValueError('page >= 1 and 1 <= page_size <= 25 required')

        caller_ctx = self._caller_context(caller_workspace, target_entry_id=entry_id)

        if purpose == 'obstacles':
            failures = self.query_failures(theory_id=caller_workspace.theory_id, entry_id=entry_id, limit=page_size)
            return {
                'policy': policy,
                'purpose': purpose,
                'query_source': 'failure_experiences',
                'total': len(failures),
                'page': 1,
                'cards': failures,
                'next_page': None,
            }

        if purpose == 'lineage':
            return self.query_lineage(caller_workspace, source_helper_id=source_helper_id, caller_ctx=caller_ctx)

        target_info = self._resolve_query_target(
            caller_workspace,
            caller_ctx,
            entry_id=entry_id,
            observation_ref=observation_ref,
            candidate_statement=candidate_statement,
        )
        with closing(connect_runtime_db(self.runtime_db_path)) as db:
            before_seq = db.execute('SELECT coalesce(max(seq),0) FROM library_events').fetchone()[0]
        query_text = target_info['target_text']
        query_sig = target_info['signature']
        import_graph = self._current_import_graph()

        if policy == 'raw_workspace_browse':
            cards = self._raw_workspace_browse_candidates(caller_ctx, query_text, import_graph)
        else:
            cards = self._structured_candidates(
                caller_ctx,
                query_text=query_text,
                query_sig=query_sig,
                purpose=purpose,
                policy=policy,
                import_graph=import_graph,
            )

        # Optional native Isabelle `premise_structure.rerank` ONLY on directly visible theorem facts!
        native_match_info = None
        if native_rerank and target_info['query_source'] == 'entry_declaration':
            direct_cards = [
                c for c in cards[:12]
                if c['entry_kind'] == 'foundation_fact'
                or c['usage_mode'] in {'direct_local_fact', 'direct_imported_fact'}
            ]
            if direct_cards:
                epoch = caller_workspace.meta['lease_epoch'] if lease_epoch is None else lease_epoch
                with caller_workspace.sync_native(epoch):
                    if caller_workspace.summary_view()['context_revision'] != caller_ctx['context_revision']:
                        raise ValueError('Context changed before native rerank')
                    native_match_info = self._try_native_rerank(
                        caller_workspace, caller_ctx['entries_by_id'][entry_id], direct_cards)

        start = (page - 1) * page_size
        page_cards = cards[start: start + page_size]
        return {
            'policy': policy,
            'purpose': purpose,
            'entry_id': entry_id,
            'context_revision': caller_ctx['context_revision'],
            'query_source': target_info['query_source'],
            'library_seq': before_seq,
            'total': len(cards),
            'page': page,
            'page_size': page_size,
            'next_page': page + 1 if start + page_size < len(cards) else None,
            'native_matching': native_match_info,
            'cards': page_cards,
        }

    def query_lineage(self, caller_workspace, *, source_helper_id: str | None = None,
                      caller_ctx: dict | None = None) -> dict:
        caller_ctx = caller_ctx or self._caller_context(caller_workspace)
        import_graph = self._current_import_graph()
        with closing(connect_runtime_db(self.runtime_db_path)) as conn:
            if source_helper_id:
                rows = conn.execute(
                    'SELECT * FROM generalization_lineage WHERE source_helper_id = ? OR helper_id = ? ORDER BY seq DESC',
                    (source_helper_id, source_helper_id),
                ).fetchall()
            else:
                rows = conn.execute('SELECT * FROM generalization_lineage ORDER BY seq DESC LIMIT 50').fetchall()
            cards = []
            for r in rows:
                if conn.execute('SELECT 1 FROM retired_theories WHERE theory_id=?', (r['theory_id'],)).fetchone():
                    continue
                art = conn.execute(
                    'SELECT * FROM live_artifacts WHERE theory_id = ? AND entry_id = ? ORDER BY seq DESC LIMIT 1',
                    (r['theory_id'], r['helper_id']),
                ).fetchone()
                usage = {'usage_mode': 'adapt_locally_only', 'can_reference_theorem_directly': False}
                if art is not None:
                    exps = self._exports_for_revision(conn, art['proof_revision_id'])
                    usage = compute_generated_usage(dict(art), exps, caller_ctx=caller_ctx, import_graph=import_graph)
                cards.append({
                    'candidate_id': r['candidate_id'],
                    'artifact_id': art['artifact_id'] if art else None,
                    'entry_kind': art['entry_kind'] if art else 'generalization_candidate',
                    'theory_id': r['theory_id'],
                    'helper_id': r['helper_id'],
                    'name': r['helper_name'],
                    'source_helper_id': r['source_helper_id'],
                    'accepted_revision_id': r['accepted_revision_id'],
                    'verified_generalization': bool(r['verified_generalization']),
                    'usage_mode': usage['usage_mode'],
                    'statement_preview': collapse_preview(art['statement'] if art else ''),
                })
            return {
                'policy': 'structured_library',
                'purpose': 'lineage',
                'query_source': 'generalization_lineage',
                'total': len(cards),
                'page': 1,
                'cards': cards,
                'next_page': None,
            }

    def _exports_for_revision(self, conn: sqlite3.Connection, proof_revision_id: str | None) -> list[dict]:
        if not proof_revision_id:
            return []
        rows = conn.execute(
            'SELECT * FROM certified_exports WHERE proof_revision_id = ? ORDER BY seq ASC',
            (proof_revision_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _batch_exports_for_revisions(self, conn: sqlite3.Connection, rev_ids: list[str]) -> dict[str, list[dict]]:
        uniq = [r for r in dict.fromkeys(rev_ids) if r]
        if not uniq:
            return {}
        out: dict[str, list[dict]] = {}
        for start in range(0, len(uniq), 200):
            chunk = uniq[start: start + 200]
            ph = ','.join('?' for _ in chunk)
            rows = conn.execute(
                f'SELECT * FROM certified_exports WHERE proof_revision_id IN ({ph}) ORDER BY seq ASC',
                tuple(chunk),
            ).fetchall()
            for r in rows:
                out.setdefault(r['proof_revision_id'], []).append(dict(r))
        return out

    def _raw_workspace_browse_candidates(self, caller_ctx: dict, query_text: str,
                                         import_graph: dict[str, set[str]]) -> list[dict]:
        """Legacy substring/token overlap browse over accepted generated entries only (L5 baseline)."""
        q_toks = set(extract_tokens(query_text))
        cards = []
        with closing(connect_runtime_db(self.runtime_db_path)) as conn:
            rows = conn.execute(
                "SELECT * FROM live_artifacts WHERE entry_kind IN ('accepted_helper', 'accepted_contract') ORDER BY seq DESC LIMIT 200"
            ).fetchall()
            arts = [dict(r) for r in rows]
            exports_by_rev = self._batch_exports_for_revisions(conn, [a['proof_revision_id'] for a in arts])
            for art in arts:
                text_toks = set(extract_tokens(art['name'] + ' ' + art['statement']))
                overlap = len(q_toks & text_toks)
                if q_toks and overlap == 0:
                    continue
                exps = exports_by_rev.get(art['proof_revision_id'], [])
                usage = compute_generated_usage(art, exps, caller_ctx=caller_ctx, import_graph=import_graph)
                cards.append((
                    overlap,
                    art['seq'],
                    self._format_short_card(art, usage, {'score': float(overlap), 'feature_source': 'raw_substring'}),
                ))
        cards.sort(key=lambda x: (-x[0], -x[1]))
        return [c[2] for c in cards]

    def _structured_candidates(self, caller_ctx: dict, *, query_text: str, query_sig: dict,
                               purpose: str, policy: str, import_graph: dict[str, set[str]]) -> list[dict]:
        enc_toks = encoded_fts_tokens(query_text).split()
        ranked = []

        # 1. Dynamic runtime artifacts (generated facts, experiences, Isar subgoals, generalization candidates)
        with closing(connect_runtime_db(self.runtime_db_path)) as conn:
            lex_scores = {}
            if enc_toks:
                for start in range(0, len(enc_toks), 48):
                    fts_q = ' OR '.join(f'"{t}"' for t in enc_toks[start: start + 48])
                    rows = conn.execute(
                        'SELECT artifact_fts.artifact_id, bm25(artifact_fts) AS rk FROM artifact_fts '
                        'JOIN live_artifacts l ON l.artifact_id=artifact_fts.artifact_id '
                        'WHERE artifact_fts MATCH ? ORDER BY rk LIMIT 150',
                        (fts_q,),
                    ).fetchall()
                    for idx, row in enumerate(rows):
                        aid = row['artifact_id']
                        lex_scores[aid] = lex_scores.get(aid, 0.0) + 1.0 / (20.0 + idx)

            if lex_scores:
                placeholders = ','.join('?' for _ in lex_scores)
                art_rows = conn.execute(
                    f'SELECT * FROM live_artifacts WHERE artifact_id IN ({placeholders})',
                    tuple(lex_scores),
                ).fetchall()
            else:
                art_rows = conn.execute(
                    'SELECT * FROM live_artifacts ORDER BY seq DESC LIMIT 80'
                ).fetchall()

            arts = [dict(r) for r in art_rows]
            exports_by_rev = self._batch_exports_for_revisions(conn, [a['proof_revision_id'] for a in arts])
            for art in arts:
                ek = art['entry_kind']
                if purpose == 'facts' and ek in {'isar_subgoal', 'generalization_candidate'}:
                    continue
                if purpose == 'similar_helper' and ek not in {'accepted_helper', 'generalization_candidate'}:
                    continue

                exps = exports_by_rev.get(art['proof_revision_id'], [])
                usage = compute_generated_usage(art, exps, caller_ctx=caller_ctx, import_graph=import_graph)

                # Under `facts_only` policy, hide all unsealed experiences, subgoals, and candidates!
                if policy == 'facts_only':
                    if ek not in {'accepted_helper', 'accepted_contract'}:
                        continue
                    if usage['usage_mode'] not in {'direct_local_fact', 'direct_imported_fact', 'importable_certified_fact'}:
                        continue

                cand_sig = {
                    'feature_source': art['feature_source'],
                    'prop_digest': art['prop_digest'],
                    'concl_head': art['concl_head'],
                    'prem_count': art['prem_count'],
                    'consts': json.loads(art['consts_json']),
                    'types': json.loads(art['types_json']),
                }
                score, reason = structural_similarity(
                    query_sig, cand_sig, lexical_score=lex_scores.get(art['artifact_id'], 0.0)
                )
                if score <= 0.0:
                    continue
                ranked.append((score, art['seq'], self._format_short_card(art, usage, reason)))

        # 2. Frozen Foundation View (`parent-premises.sqlite`) when purpose allows facts
        if purpose in {'all', 'facts'} and self.foundation_db_path and self.foundation_db_path.is_file():
            for fcard, fscore in self._query_foundation_facts(query_text, query_sig, limit=25):
                ranked.append((fscore, 0, fcard))

        ranked.sort(key=lambda item: (-item[0], -item[1], item[2]['artifact_id']))
        return [item[2] for item in ranked[:100]]

    def _ensure_foundation_meta(self) -> tuple[bool, str, Path | None]:
        """Inspect foundation DB schema once and materialize hex-FTS5 sidecar index for v1 DBs."""
        if self._foundation_meta_cache is not None:
            return self._foundation_meta_cache
        with self._write_lock:
            if self._foundation_meta_cache is not None:
                return self._foundation_meta_cache
            with closing(sqlite3.connect(self.foundation_db_path.as_uri() + '?mode=ro', uri=True)) as fdb:
                tables = {
                    r[0] for r in fdb.execute(
                        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
                    ).fetchall()
                }
                cols = {r[1] for r in fdb.execute('PRAGMA table_info(premises)').fetchall()}
                digest_col = 'proposition_digest' if 'proposition_digest' in cols else 'normalized_statement_sha256'
                if 'premise_search' in tables:
                    self._foundation_meta_cache = (True, digest_col, None)
                    return self._foundation_meta_cache

                # Legacy v1 `parent-premises.sqlite` (e.g. 77,665 seL4 premises): build atomic cached FTS5 index!
                st = self.foundation_db_path.stat()
                cache_key = hashlib.sha256(
                    f'{self.foundation_db_path}:{st.st_size}:{st.st_mtime_ns}'.encode('utf-8')
                ).hexdigest()[:20]
                self.foundation_index_dir.mkdir(parents=True, exist_ok=True)
                idx_path = self.foundation_index_dir / f'foundation-fts-{cache_key}.sqlite'
                if not idx_path.is_file():
                    tmp_idx = self.foundation_index_dir / f'.building-{cache_key}-{uuid4().hex[:8]}.sqlite'
                    try:
                        with closing(sqlite3.connect(tmp_idx)) as dst:
                            dst.execute('PRAGMA journal_mode=OFF;')
                            dst.execute('PRAGMA synchronous=OFF;')
                            dst.execute('CREATE VIRTUAL TABLE fts USING fts5(record_id UNINDEXED, name, statement);')
                            src_rows = fdb.execute(
                                'SELECT record_id, canonical_name, exact_statement FROM premises'
                            ).fetchall()
                            dst.executemany(
                                'INSERT INTO fts VALUES (?,?,?)',
                                ((rid, encoded_fts_tokens(name), encoded_fts_tokens(stmt)) for rid, name, stmt in src_rows),
                            )
                            dst.commit()
                        tmp_idx.replace(idx_path)
                    finally:
                        if tmp_idx.exists():
                            tmp_idx.unlink(missing_ok=True)
                self._foundation_meta_cache = (False, digest_col, idx_path)
                return self._foundation_meta_cache

    def _query_foundation_facts(self, query_text: str, query_sig: dict, *, limit: int = 25) -> list[tuple[dict, float]]:
        has_v2_fts, digest_col, sidecar_idx = self._ensure_foundation_meta()
        out = []
        with closing(sqlite3.connect(self.foundation_db_path.as_uri() + '?mode=ro', uri=True)) as fdb:
            fdb.row_factory = sqlite3.Row
            if has_v2_fts:
                raw_toks = extract_tokens(query_text)[:32]
                if not raw_toks:
                    return []
                fts_q = ' OR '.join('"' + t.replace('"', '""') + '"' for t in raw_toks)
                try:
                    rows = fdb.execute(
                        f'''SELECT p.record_id, p.canonical_name, p.declaration_name, p.fact_index,
                                   p.exact_statement, p.{digest_col} AS prop_digest, p.owner_theory,
                                   bm25(premise_search) AS rk
                            FROM premise_search
                            JOIN premises p ON p.rowid = premise_search.rowid
                            WHERE premise_search MATCH ?
                            ORDER BY rk LIMIT ?''',
                        (fts_q, limit),
                    ).fetchall()
                except sqlite3.OperationalError:
                    return []
            else:
                enc_toks = encoded_fts_tokens(query_text).split()[:32]
                if not enc_toks or sidecar_idx is None:
                    return []
                fts_q = ' OR '.join(f'"{t}"' for t in enc_toks)
                with closing(sqlite3.connect(sidecar_idx.as_uri() + '?mode=ro', uri=True)) as idb:
                    mrows = idb.execute(
                        'SELECT record_id, bm25(fts) AS rk FROM fts WHERE fts MATCH ? ORDER BY rk LIMIT ?',
                        (fts_q, limit),
                    ).fetchall()
                if not mrows:
                    return []
                ordered_ids = [r[0] for r in mrows]
                ph = ','.join('?' for _ in ordered_ids)
                by_id = {
                    r['record_id']: r
                    for r in fdb.execute(
                        f'''SELECT record_id, canonical_name, declaration_name, fact_index,
                                   exact_statement, {digest_col} AS prop_digest, owner_theory
                            FROM premises WHERE record_id IN ({ph})''',
                        tuple(ordered_ids),
                    ).fetchall()
                }
                rows = [by_id[rid] for rid in ordered_ids if rid in by_id]

            for idx, r in enumerate(rows):
                lex = 1.0 / (25.0 + idx)
                csig = syntax_signature(r['exact_statement'])
                csig['prop_digest'] = r['prop_digest']
                score, reason = structural_similarity(query_sig, csig, lexical_score=lex)
                fidx = int(r['fact_index'])
                card = {
                    'artifact_id': f'found:{r["record_id"]}',
                    'entry_kind': 'foundation_fact',
                    'usage_mode': 'direct_imported_fact',
                    'can_reference_theorem_directly': True,
                    'source_theory': r['owner_theory'],
                    'name': r['canonical_name'],
                    'statement_preview': collapse_preview(r['exact_statement'], max_chars=140),
                    'context_summary': 'frozen_foundation',
                    'match_reason': {
                        'score': reason.get('score'),
                        'feature_source': reason.get('feature_source'),
                        'shared_consts': reason.get('shared_consts', [])[:3],
                    },
                }
                if r['declaration_name'] != r['canonical_name'] or fidx != 0:
                    card['declaration_name'] = r['declaration_name']
                    card['fact_index'] = fidx
                out.append((card, score))
        return out

    def _format_short_card(self, art: dict, usage: dict, match_reason: dict) -> dict:
        ctx = json.loads(art['context_json'])
        ctx_summary = 'top_level' if not ctx else f'{len(ctx)}_scope_block(s)'
        card = {
            'artifact_id': art['artifact_id'],
            'entry_kind': art['entry_kind'],
            'usage_mode': usage['usage_mode'],
            'can_reference_theorem_directly': usage['can_reference_theorem_directly'],
            'source_theory': art['theory_id'],
            'name': art['name'],
            'statement_preview': collapse_preview(art['statement'], max_chars=140),
            'concl_head': art['concl_head'] or '',
            'prem_count': art['prem_count'],
            'context_summary': ctx_summary,
            'match_reason': {
                'score': match_reason.get('score'),
                'feature_source': match_reason.get('feature_source'),
                'shared_consts': match_reason.get('shared_consts', [])[:3],
            },
        }
        if art.get('parent_artifact_id'):
            card['parent_artifact_id'] = art['parent_artifact_id']
            card['line_range'] = [art['line_start'], art['line_end']]
        if usage.get('import_option'):
            card['import_option'] = usage['import_option']
        if usage.get('bound_export'):
            card['bound_export'] = usage['bound_export']
        return card

    def _try_native_rerank(self, caller_workspace, node: dict, direct_cards: list[dict]):
        from regen.checker import premise_structure
        cands = []
        for c in direct_cards:
            if c['entry_kind'] == 'foundation_fact':
                cands.append({
                    'record_id': c['artifact_id'],
                    'canonical_name': c['name'],
                    'declaration_name': c.get('declaration_name', c['name']),
                    'fact_index': int(c.get('fact_index', 0)),
                    'proposition_digest': c.get('proposition_digest', ''),
                })
            elif c['usage_mode'] == 'direct_imported_fact' and c.get('bound_export'):
                be = c['bound_export']
                cands.append({
                    'record_id': c['artifact_id'],
                    'canonical_name': be['exported_canonical_name'],
                    'declaration_name': be['exported_canonical_name'],
                    'fact_index': be['fact_index'],
                })
            elif c['usage_mode'] == 'direct_local_fact':
                cands.append({
                    'record_id': c['artifact_id'],
                    'canonical_name': c['name'],
                    'declaration_name': c['name'],
                    'fact_index': 0,
                })
        if not cands:
            return None
        return premise_structure.rerank(
            caller_workspace.checker,
            {'node': {'id': node['id'], 'statement': node['statement'], 'context': node.get('context', [])}},
            cands,
        )

    def expand(self, caller_workspace, *, artifact_id: str,
               fields: list[str] | tuple[str, ...] = ('statement', 'context', 'proof_body', 'dependencies'),
               policy: str = 'structured_library', consumer_entry_id: str | None = None) -> dict:
        """On-demand expansion reading immutable accepted ProofCommits snapshots & logging read feedback."""
        if policy not in POLICIES:
            raise ValueError(f'policy must be one of {sorted(POLICIES)}')
        allowed_fields = {'statement', 'context', 'proof_body', 'dependencies', 'lineage'}
        req_fields = list(dict.fromkeys(fields))
        if not req_fields or set(req_fields) - allowed_fields:
            raise ValueError(f'fields must be a non-empty subset of {sorted(allowed_fields)}')
        if policy == 'facts_only' and 'proof_body' in req_fields:
            raise PermissionError('Policy facts_only prohibits expanding proof_body scripts')

        caller_ctx = self._caller_context(caller_workspace, target_entry_id=consumer_entry_id)
        import_graph = self._current_import_graph()

        if artifact_id.startswith('found:'):
            rec_id = artifact_id[len('found:'):]
            if not self.foundation_db_path or not self.foundation_db_path.is_file():
                raise ValueError('Foundation database unavailable')
            with closing(sqlite3.connect(self.foundation_db_path.as_uri() + '?mode=ro', uri=True)) as fdb:
                fdb.row_factory = sqlite3.Row
                row = fdb.execute('SELECT * FROM premises WHERE record_id = ?', (rec_id,)).fetchone()
                if row is None:
                    raise ValueError(f'Unknown foundation artifact: {artifact_id}')
                payload = {
                    'artifact_id': artifact_id,
                    'entry_kind': 'foundation_fact',
                    'usage_mode': 'direct_imported_fact',
                    'can_reference_theorem_directly': True,
                    'name': row['canonical_name'],
                    'statement': row['exact_statement'],
                    'owner_theory': row['owner_theory'],
                }
            delivered_chars = len(json.dumps(payload, ensure_ascii=False))
            with self._write_lock, closing(connect_runtime_db(self.runtime_db_path)) as conn:
                self._begin_immediate(conn)
                try:
                    conn.execute(
                        '''INSERT INTO consumption_feedback(
                            feedback_id, kind, source_artifact_id, source_theory, source_entry_id,
                            source_revision_id, consumer_theory, consumer_entry_id, consumer_revision_id,
                            seal_id, exported_canonical_name, fact_index, task_id, chars_delivered,
                            meta_json, created_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (
                            'fb:expand:' + uuid4().hex[:20], 'expanded', artifact_id,
                            payload['owner_theory'], rec_id, None,
                            caller_ctx['theory_id'], consumer_entry_id, None, None, None, None, None,
                            delivered_chars, json.dumps({'fields': req_fields, 'foundation': True}), time.time(),
                        ),
                    )
                    conn.execute('COMMIT;')
                except BaseException:
                    conn.execute('ROLLBACK;')
                    raise
            return payload

        with self._write_lock, closing(connect_runtime_db(self.runtime_db_path)) as conn:
            row = conn.execute('''SELECT * FROM artifacts a WHERE a.artifact_id = ?
                                  AND NOT EXISTS (SELECT 1 FROM retired_theories r
                                                  WHERE r.theory_id=a.theory_id)''', (artifact_id,)).fetchone()
            if row is None:
                raise ValueError(f'Unknown Library artifact_id: {artifact_id}')
            art = dict(row)
            exps = self._exports_for_revision(conn, art['proof_revision_id'])
            usage = compute_generated_usage(art, exps, caller_ctx=caller_ctx, import_graph=import_graph)

            if policy == 'facts_only' and usage['usage_mode'] not in {
                'direct_local_fact', 'direct_imported_fact', 'importable_certified_fact'
            }:
                raise PermissionError('Policy facts_only prohibits expanding uncertified experience artifacts')

            payload = {
                'artifact_id': art['artifact_id'],
                'entry_kind': art['entry_kind'],
                'usage_mode': usage['usage_mode'],
                'can_reference_theorem_directly': usage['can_reference_theorem_directly'],
                'usage_notice': usage['usage_notice'],
                'source_theory': art['theory_id'],
                'source_entry_id': art['entry_id'],
                'name': art['name'],
                'proof_revision_id': art['proof_revision_id'],
                'commit_id': art['commit_id'],
            }
            if usage.get('import_option'):
                payload['import_option'] = usage['import_option']
            if usage.get('bound_export'):
                payload['bound_export'] = usage['bound_export']

            if 'statement' in req_fields:
                payload['statement'] = art['statement']
            if 'context' in req_fields:
                payload['context'] = json.loads(art['context_json'])
            if 'dependencies' in req_fields:
                payload['dependencies'] = json.loads(art['local_deps_json'])
            if 'lineage' in req_fields:
                payload['lineage'] = json.loads(art['lineage_json']) if art['lineage_json'] else None

            if 'proof_body' in req_fields:
                if art['commit_id'] and art['acceptance_dir'] and art['commit_sequence']:
                    # Authoritative read from immutable ProofCommits commit file (never mutable draft.thy!)
                    cpath = Path(art['acceptance_dir']) / 'commits' / f"{int(art['commit_sequence']):06d}.json"
                    crec = read_artifact(cpath)
                    if crec.get('commit_id') != art['commit_id']:
                        raise ValueError('Immutable ProofCommits commit_id verification failed on expand')
                    full_script = crec['state']['proofs'][art['entry_id']]
                    if digest(full_script) != art['proof_sha256']:
                        raise ValueError('Immutable proof_body SHA-256 mismatch on expand')
                    if art['entry_kind'] == 'isar_subgoal' and art['line_start']:
                        lines = full_script.splitlines()
                        lo = max(0, int(art['line_start']) - 2)
                        hi = min(len(lines), int(art['line_end'] or art['line_start']) + 6)
                        payload['subgoal_window'] = '\n'.join(lines[lo:hi])
                        payload['parent_artifact_id'] = art['parent_artifact_id']
                    payload['proof_body'] = full_script
                else:
                    payload['proof_body'] = None

            delivered_chars = len(json.dumps(payload, ensure_ascii=False))
            self._begin_immediate(conn)
            try:
                fb_id = 'fb:expand:' + uuid4().hex[:20]
                conn.execute(
                    '''INSERT INTO consumption_feedback(
                        feedback_id, kind, source_artifact_id, source_theory, source_entry_id,
                        source_revision_id, consumer_theory, consumer_entry_id, consumer_revision_id,
                        seal_id, exported_canonical_name, fact_index, task_id, chars_delivered,
                        meta_json, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (
                        fb_id, 'expanded', art['artifact_id'], art['theory_id'], art['entry_id'],
                        art['proof_revision_id'], caller_ctx['theory_id'], consumer_entry_id,
                        None, None, None, None, None, delivered_chars,
                        json.dumps({'fields': req_fields}), time.time(),
                    ),
                )
                conn.execute('COMMIT;')
            except BaseException:
                conn.execute('ROLLBACK;')
                raise

        return payload

    def count_new_relevant(self, caller_workspace, *, after_seq: int | None = None) -> dict:
        """Purely read-only scheduler relevance count R(T); NEVER mutates any cursor or window (L4)."""
        caller_ctx = self._caller_context(caller_workspace)
        last_seq = caller_workspace.meta.get('library_cursor', 0) if after_seq is None else int(after_seq)
        with closing(connect_runtime_db(self.runtime_db_path)) as conn:
            max_row = conn.execute('SELECT COALESCE(MAX(seq), 0) AS m FROM library_events').fetchone()
            upper_seq = int(max_row['m'])
            rows = conn.execute(
                '''SELECT COUNT(*) AS cnt
                   FROM live_artifacts
                   WHERE seq > ? AND seq <= ?
                     AND theory_id != ?
                     AND entry_kind IN ('accepted_helper', 'accepted_contract', 'generalization_candidate')
                     AND NOT EXISTS (SELECT 1 FROM rechecked_commits rc WHERE rc.commit_id=live_artifacts.commit_id)''',
                (last_seq, upper_seq, caller_ctx['theory_id']),
            ).fetchone()
            return {
                'theory_id': caller_ctx['theory_id'],
                'after_seq': last_seq,
                'upper_seq': upper_seq,
                'new_relevant_count': int(rows['cnt']),
            }

    def query_since(self, caller_workspace, *, lease_epoch: int, window_id: str | None = None,
                    page: int = 1, page_size: int = 10, ack: bool = False,
                    policy: str = 'structured_library', after_send=None) -> dict:
        """Fixed-window `(last_seq, upper_seq]` incremental recall with lease-fenced cursor ack (L4)."""
        if policy not in POLICIES:
            raise ValueError(f'policy must be one of {sorted(POLICIES)}')
        if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 50:
            raise ValueError('page >= 1 and 1 <= page_size <= 50 required')

        # Strict lease check: stale Worker cannot open/read/advance lease-bound cursor windows!
        with caller_workspace._lock:
            caller_workspace._assert_lease(lease_epoch)
            last_seq = int(caller_workspace.meta.get('library_cursor', 0))

        caller_ctx = self._caller_context(caller_workspace)
        import_graph = self._current_import_graph()

        with self._write_lock, closing(connect_runtime_db(self.runtime_db_path)) as conn:
            win_row = None
            if window_id is not None:
                win_row = conn.execute(
                    'SELECT * FROM since_windows WHERE window_id = ? AND theory_id = ?',
                    (window_id, caller_ctx['theory_id']),
                ).fetchone()
                if win_row is None:
                    raise ValueError('Unknown or expired window')
                if int(win_row['lease_epoch']) != lease_epoch:
                    raise ValueError('Window belongs to another lease. Open a new window.')
                if int(win_row['context_revision']) != caller_ctx['context_revision']:
                    raise ValueError('Window context changed')

            if win_row is None:
                max_row = conn.execute('SELECT COALESCE(MAX(seq), 0) AS m FROM library_events').fetchone()
                upper_seq = max(last_seq, int(max_row['m']))
                art_rows = conn.execute(
                    '''SELECT artifact_id FROM live_artifacts
                       WHERE seq > ? AND seq <= ?
                         AND theory_id != ?
                         AND entry_kind IN ('accepted_helper', 'accepted_contract', 'generalization_candidate')
                     AND NOT EXISTS (SELECT 1 FROM rechecked_commits rc WHERE rc.commit_id=live_artifacts.commit_id)
                       ORDER BY seq ASC, artifact_id ASC''',
                    (last_seq, upper_seq, caller_ctx['theory_id']),
                ).fetchall()
                frozen_ids = [r['artifact_id'] for r in art_rows]
                window_id = 'win:' + uuid4().hex[:16]
                self._begin_immediate(conn)
                try:
                    conn.execute(
                        '''INSERT INTO since_windows(
                            window_id, theory_id, lease_epoch, last_seq, upper_seq,
                            context_revision, artifact_ids_json, created_at
                        ) VALUES (?,?,?,?,?,?,?,?)''',
                        (
                            window_id, caller_ctx['theory_id'], int(lease_epoch),
                            last_seq, upper_seq, caller_ctx['context_revision'],
                            json.dumps(frozen_ids), time.time(),
                        ),
                    )
                    conn.execute(
                        '''DELETE FROM since_windows
                           WHERE theory_id = ?
                             AND window_id NOT IN (
                                 SELECT window_id FROM since_windows
                                 WHERE theory_id = ? ORDER BY created_at DESC LIMIT 16
                             )''',
                        (caller_ctx['theory_id'], caller_ctx['theory_id']),
                    )
                    conn.execute('COMMIT;')
                except BaseException:
                    conn.execute('ROLLBACK;')
                    raise
            else:
                last_seq = int(win_row['last_seq'])
                upper_seq = int(win_row['upper_seq'])
                frozen_ids = json.loads(win_row['artifact_ids_json'])

            last_page = max(1, (len(frozen_ids) + page_size - 1) // page_size)
            pages = conn.execute('SELECT * FROM delivered_pages WHERE window_id=?', (window_id,)).fetchall()
            if page > last_page or any(r['width'] != page_size or r['policy'] != policy for r in pages):
                raise ValueError('Invalid page or window policy')
            if ack and frozen_ids and (page != last_page or len(pages) != last_page):
                raise ValueError('Read all pages before acknowledging this window')
            start = (page - 1) * page_size
            slice_ids = frozen_ids[start: start + page_size]
            cards = []
            if slice_ids:
                ph = ','.join('?' for _ in slice_ids)
                art_by_id = {
                    r['artifact_id']: dict(r)
                    for r in conn.execute(
                        f'SELECT * FROM live_artifacts WHERE artifact_id IN ({ph})',
                        tuple(slice_ids),
                    ).fetchall()
                }
                exports_by_rev = self._batch_exports_for_revisions(
                    conn, [a['proof_revision_id'] for a in art_by_id.values()]
                )
                for aid in slice_ids:
                    art = art_by_id.get(aid)
                    if art is None:
                        continue
                    exps = exports_by_rev.get(art['proof_revision_id'], [])
                    usage = compute_generated_usage(art, exps, caller_ctx=caller_ctx, import_graph=import_graph)
                    if policy == 'facts_only' and usage['usage_mode'] not in {
                        'direct_local_fact', 'direct_imported_fact', 'importable_certified_fact'
                    }:
                        continue
                    cards.append(self._format_short_card(art, usage, {'score': 1.0, 'feature_source': art['feature_source']}))

            delivery = (window_id, page, page_size, policy)
            if after_send is None:
                conn.execute('INSERT OR IGNORE INTO delivered_pages VALUES (?, ?, ?, ?)', delivery)
            else:
                def confirm():
                    with self._write_lock, closing(connect_runtime_db(self.runtime_db_path)) as db, db:
                        db.execute('INSERT OR IGNORE INTO delivered_pages SELECT ?, ?, ?, ? '
                                   'WHERE EXISTS(SELECT 1 FROM since_windows WHERE window_id=?)',
                                   (*delivery, window_id))
                after_send.append(confirm)
        has_more = (start + page_size) < len(frozen_ids)
        cursor_advanced_to = None
        if ack and not has_more:
            with caller_workspace._lock:
                caller_workspace._assert_lease(lease_epoch)
                if (caller_workspace.meta['library_cursor'] not in (last_seq, upper_seq)
                        or caller_workspace.summary_view()['context_revision'] != caller_ctx['context_revision']):
                    raise ValueError('Stale window')
                cursor_advanced_to = caller_workspace.advance_library_cursor(
                    lease_epoch=lease_epoch, new_cursor=upper_seq)

        return {
            'window_id': window_id,
            'last_seq': last_seq,
            'upper_seq': upper_seq,
            'page': page,
            'page_size': page_size,
            'total_in_window': len(frozen_ids),
            'next_page': page + 1 if has_more else None,
            'cursor_advanced_to': cursor_advanced_to,
            'persisted_cursor': caller_workspace.meta.get('library_cursor', 0),
            'cards': cards,
        }

    # ------------------------------------------------------------------
    # L5 Campaign Metrics & Cost/LOC Accounting
    # ------------------------------------------------------------------

    def campaign_metrics_report(self, workspaces: list, *, policy: str = 'structured_library') -> dict:
        """Compute non-double-counted cost, native helper reuse pairs, adaptations, and total proof LOC (L5)."""
        total_specs = 0
        completed_specs = 0
        total_proof_loc = 0
        helper_loc = 0
        contract_loc = 0
        retrieval_chars = 0
        retrieval_est_tokens = 0
        model_input_tokens = 0
        model_output_tokens = 0
        model_cached_tokens = 0
        native_checks = 0

        for ws in workspaces:
            state = ws.journal.replay(repair=False) or {}
            proofs = state.get('proofs', {})
            nodes_by_id = {n['id']: n for n in (state.get('graph') or {}).get('nodes', ())}
            fixed_ids = {c['contract_id'] for c in ws.package.get('contracts', ())}
            total_specs += len(fixed_ids)
            completed_specs += sum(1 for cid in fixed_ids if cid in proofs)

            for eid, pbody in proofs.items():
                loc = _proof_loc(pbody)
                total_proof_loc += loc
                node = nodes_by_id.get(eid) or {}
                if node.get('role') == 'contract':
                    contract_loc += loc
                else:
                    helper_loc += loc

            cl = ws.meta.get('cost_ledger') or {}
            retrieval_chars += int(cl.get('retrieval_chars', 0))
            retrieval_est_tokens += int(cl.get('retrieval_est_tokens', 0))
            model_input_tokens += int(cl.get('model_input_tokens', 0))
            model_output_tokens += int(cl.get('model_output_tokens', 0))
            model_cached_tokens += int(cl.get('model_cached_tokens', 0))
            native_checks += int(cl.get('native_checks', 0))

        with closing(connect_runtime_db(self.runtime_db_path)) as conn:
            expands = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(chars_delivered), 0) AS ch "
                "FROM consumption_feedback WHERE kind = 'expanded'"
            ).fetchone()
            adapt_try = conn.execute(
                "SELECT COUNT(*) AS c FROM consumption_feedback WHERE kind = 'adaptation_attempted'"
            ).fetchone()['c']
            adapt_ok = conn.execute(
                "SELECT COUNT(*) AS c FROM consumption_feedback WHERE kind = 'adaptation_succeeded'"
            ).fetchone()['c']
            native_rows = conn.execute(
                "SELECT source_theory, consumer_theory, source_revision_id, consumer_revision_id "
                "FROM consumption_feedback WHERE kind = 'native_theorem_used'"
            ).fetchall()
            verified_gens = conn.execute(
                "SELECT COUNT(*) AS c FROM generalization_lineage WHERE verified_generalization = 1"
            ).fetchone()['c']

        active = {rev for ws in workspaces for rev in ws.meta['accepted_revisions'].values()}
        helper_versions = {ws.meta['accepted_revisions'][n['id']] for ws in workspaces
                           for n in ws.journal.replay()['graph']['nodes']
                           if n['role'] == 'helper' and n['id'] in ws.meta['accepted_revisions']}
        native_rows = [r for r in native_rows if r['source_revision_id'] in active
                       and r['consumer_revision_id'] in active]
        distinct_pairs = {(r['source_revision_id'], r['consumer_revision_id']) for r in native_rows}
        cross_theory_pairs = {
            (r['source_revision_id'], r['consumer_revision_id'])
            for r in native_rows
            if r['source_theory'] != r['consumer_theory']
        }
        intra_theory_pairs = distinct_pairs - cross_theory_pairs

        # Note: model_total_tokens reflects actual LLM API input+output (which already includes
        # tool outputs fed into the prompt); retrieval_est_tokens is reported separately and NEVER added on top!
        return {
            'policy': policy,
            'fixed_specs_total': total_specs,
            'fixed_specs_completed': completed_specs,
            'fixed_spec_coverage': round(completed_specs / max(1, total_specs), 4),
            'total_proof_loc': total_proof_loc,
            'contract_proof_loc': contract_loc,
            'helper_proof_loc': helper_loc,
            'retrieval_delivery': {
                'delivered_chars': retrieval_chars,
                'estimated_tokens': retrieval_est_tokens,
                'expand_calls': int(expands['c']),
                'expand_chars': int(expands['ch']),
            },
            'model_api_tokens': {
                'input_tokens': model_input_tokens,
                'output_tokens': model_output_tokens,
                'cached_input_tokens': model_cached_tokens,
                'total_api_tokens': model_input_tokens + model_output_tokens,
            },
            'reuse_and_consumption': {
                'adaptation_attempts': int(adapt_try),
                'adaptation_successes': int(adapt_ok),
                'distinct_native_helper_consumer_pairs': sum(src in helper_versions for src, _ in distinct_pairs),
                'distinct_native_fact_consumer_pairs': len(distinct_pairs),
                'intra_theory_native_pairs': len(intra_theory_pairs),
                'cross_theory_native_pairs': len(cross_theory_pairs),
                'verified_generalizations': int(verified_gens),
            },
            'native_checks': native_checks,
        }
