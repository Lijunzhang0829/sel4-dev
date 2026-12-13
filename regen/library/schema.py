"""SQLite WAL schema and constants for the dynamic Repository Proof Library."""
import sqlite3

POLICIES = frozenset({'facts_only', 'raw_workspace_browse', 'structured_library'})
USAGE_MODES = frozenset({
    'direct_local_fact',
    'direct_imported_fact',
    'importable_certified_fact',
    'adapt_locally_only',
})
ENTRY_KINDS = frozenset({
    'foundation_fact',
    'accepted_helper',
    'accepted_contract',
    'isar_subgoal',
    'generalization_candidate',
})
FAILURE_CLASSES = frozenset({'proof_blocked', 'environment_error', 'timeout'})

RUNTIME_SCHEMA_SQL = '''
PRAGMA user_version = 1;

CREATE TABLE IF NOT EXISTS library_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE,
    payload_sha256 TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    theory_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    campaign_id TEXT NOT NULL,
    theory_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    entry_kind TEXT NOT NULL,
    entry_role TEXT NOT NULL,
    name TEXT NOT NULL,
    statement TEXT NOT NULL,
    context_json TEXT NOT NULL,
    context_revision INTEGER NOT NULL,
    commit_id TEXT,
    commit_sequence INTEGER,
    acceptance_dir TEXT,
    evidence_path TEXT,
    proof_revision_id TEXT,
    proof_sha256 TEXT,
    parent_artifact_id TEXT,
    line_start INTEGER,
    line_end INTEGER,
    feature_source TEXT NOT NULL,
    prop_digest TEXT,
    concl_head TEXT,
    prem_count INTEGER,
    consts_json TEXT NOT NULL,
    types_json TEXT NOT NULL,
    typed_term_ref TEXT,
    env_version TEXT,
    local_deps_json TEXT NOT NULL,
    lineage_json TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS retired_theories (theory_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS rechecked_commits (commit_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS import_heads (theory_id TEXT PRIMARY KEY, revision INTEGER NOT NULL);
CREATE VIEW IF NOT EXISTS live_artifacts AS
SELECT a.* FROM artifacts a
WHERE NOT EXISTS (SELECT 1 FROM retired_theories r WHERE r.theory_id=a.theory_id)
AND (a.proof_revision_id IS NULL OR NOT EXISTS (
    SELECT 1 FROM import_heads h WHERE h.theory_id=a.theory_id AND h.revision>a.context_revision
));
CREATE TABLE IF NOT EXISTS delivered_pages (
    window_id TEXT NOT NULL REFERENCES since_windows(window_id) ON DELETE CASCADE,
    page INTEGER NOT NULL, width INTEGER NOT NULL, policy TEXT NOT NULL,
    PRIMARY KEY(window_id,page)
);
CREATE INDEX IF NOT EXISTS idx_artifacts_seq ON artifacts(seq);
CREATE INDEX IF NOT EXISTS idx_artifacts_theory_entry ON artifacts(theory_id, entry_id);
CREATE INDEX IF NOT EXISTS idx_artifacts_revision ON artifacts(proof_revision_id);
CREATE INDEX IF NOT EXISTS idx_artifacts_prop_digest ON artifacts(prop_digest);

CREATE VIRTUAL TABLE IF NOT EXISTS artifact_fts USING fts5(
    artifact_id UNINDEXED,
    name_tokens,
    statement_tokens,
    context_tokens,
    const_tokens
);

CREATE TABLE IF NOT EXISTS certified_exports (
    export_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    campaign_id TEXT NOT NULL,
    theory_id TEXT NOT NULL,
    checkpoint_theory TEXT NOT NULL,
    import_name TEXT NOT NULL,
    seal_id TEXT NOT NULL,
    commit_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    proof_revision_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    exported_canonical_name TEXT NOT NULL,
    fact_index INTEGER NOT NULL,
    seal_path TEXT,
    UNIQUE(seal_id, exported_canonical_name, fact_index)
);

CREATE INDEX IF NOT EXISTS idx_exports_revision ON certified_exports(proof_revision_id);
CREATE INDEX IF NOT EXISTS idx_exports_lookup ON certified_exports(exported_canonical_name, fact_index);

CREATE TABLE IF NOT EXISTS generalization_lineage (
    candidate_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    theory_id TEXT NOT NULL,
    helper_id TEXT NOT NULL,
    helper_name TEXT NOT NULL,
    source_helper_id TEXT,
    source_artifact_id TEXT,
    parameterized_json TEXT NOT NULL,
    retained_assumptions_json TEXT NOT NULL,
    intended_consumers_json TEXT NOT NULL,
    accepted_revision_id TEXT,
    verified_generalization INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_lineage_source ON generalization_lineage(source_helper_id);
CREATE INDEX IF NOT EXISTS idx_lineage_theory_helper ON generalization_lineage(theory_id, helper_id);

CREATE TABLE IF NOT EXISTS consumption_feedback (
    feedback_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    source_artifact_id TEXT,
    source_theory TEXT,
    source_entry_id TEXT,
    source_revision_id TEXT,
    consumer_theory TEXT NOT NULL,
    consumer_entry_id TEXT,
    consumer_revision_id TEXT,
    seal_id TEXT,
    exported_canonical_name TEXT,
    fact_index INTEGER,
    task_id TEXT,
    chars_delivered INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_feedback_kind ON consumption_feedback(kind);
CREATE INDEX IF NOT EXISTS idx_feedback_source_rev ON consumption_feedback(source_revision_id);
CREATE INDEX IF NOT EXISTS idx_feedback_source_art ON consumption_feedback(source_artifact_id);

CREATE TABLE IF NOT EXISTS unresolved_dependencies (
    dep_key TEXT PRIMARY KEY,
    consumer_theory TEXT NOT NULL,
    consumer_entry_id TEXT NOT NULL,
    consumer_revision_id TEXT NOT NULL,
    commit_id TEXT NOT NULL,
    provider_bindings_json TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    fact_index INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS failure_experiences (
    failure_id TEXT PRIMARY KEY,
    theory_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    context_revision INTEGER NOT NULL,
    imports_json TEXT NOT NULL,
    failure_class TEXT NOT NULL,
    residual_goals_json TEXT NOT NULL,
    diagnostic_summary TEXT NOT NULL,
    task_id TEXT,
    source_sha256 TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_failures_theory_entry ON failure_experiences(theory_id, entry_id);

CREATE TABLE IF NOT EXISTS since_windows (
    window_id TEXT PRIMARY KEY,
    theory_id TEXT NOT NULL,
    lease_epoch INTEGER NOT NULL,
    last_seq INTEGER NOT NULL,
    upper_seq INTEGER NOT NULL,
    context_revision INTEGER NOT NULL,
    artifact_ids_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
'''


def connect_runtime_db(path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL;')
    conn.execute('PRAGMA synchronous=NORMAL;')
    conn.execute('PRAGMA busy_timeout=30000;')
    conn.execute('PRAGMA foreign_keys=ON;')
    return conn
