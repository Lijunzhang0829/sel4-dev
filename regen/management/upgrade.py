"""Explicit pinned recovery for a stopped wall-clock campaign.

Called under campaign.lock. The original identity stays immutable. SQLite is
the decision log, so a crash before exporting the JSON record is replayable.
"""
from contextlib import closing
import hashlib
import json
import os
import sqlite3
import subprocess

from regen.checker._runtime_io import digest, durable
from regen.checker.seal_evidence import validate_seal
from regen.construction.workspace import _validate_journal_transition
from regen.execution.proof_commits import ProofCommits

UNKNOWN = 'interrupted_usage_unknown'
ALLOWED = {
    'checker/batch_checker.py', 'construction/agent_harness.py',
    'construction/independent_checks.py', 'construction/workspace.py',
    'management/__main__.py', 'management/budget.py', 'management/campaign.py',
    'management/model_worker.py', 'management/reporting.py', 'management/snapshots.py',
    'management/scheduler.py', 'management/telemetry.py', 'management/upgrade.py', 'management/workers.py',
}


def checkpoint(root, campaign, packages):
    heads = {}
    for name, pkg in packages.items():
        w = root / 'theories' / name
        if json.loads((w / 'spec_manifest.json').read_text()) != pkg:
            raise ValueError('Upgrade requires unchanged ownership')
        snap = ProofCommits(w / 'acceptance', dict(run_id=campaign, theory=name),
                            _validate_journal_transition(lambda: pkg)).replay_snapshot()
        meta = json.loads((w / 'construction_state.json').read_text())
        proofs = set(snap['state']['proofs'])
        fixed = set(pkg['contract_ids'])
        green = {k for k, v in meta['spec_status'].items() if v == 'green'}
        if proofs != set(meta['accepted_revisions']) or green != proofs & fixed:
            raise ValueError('Inconsistent accepted revisions: ' + name)
        path = w / 'publication.json'
        if meta['sealed'] != path.exists():
            raise ValueError('Incomplete publication: ' + name)
        if path.exists():
            rec = json.loads(path.read_text())
            if rec['commit_id'] != snap['commit_id']:
                raise ValueError('Stale seal')
            validate_seal(rec['sealed_state'], rec['seal_evidence'])
        heads[name] = dict(commit=snap['commit_id'], specs=len(green),
                           helpers=len(proofs - fixed), sealed=meta['sealed'])
    return heads


def audit_tails(root, db, ids):
    rows = db.execute('SELECT * FROM operations WHERE usage IS NULL').fetchall()
    if sorted(ids) != sorted(row['id'] for row in rows):
        raise ValueError('Must explicitly identify every interrupted operation')
    active = set(subprocess.check_output(['docker','ps','--format','{{.Names}}'], text=True).splitlines())
    evidence = {}
    for row in rows:
        key = row['id']
        if (row['launch_state'] != 'started' or not row['pid'] or row['pid'] <= 0
                or row['observed_usage'] is not None or row['tokens'] is not None
                or db.execute('SELECT 1 FROM turn_receipts WHERE operation_id=?', (key,)).fetchone()
                or {'regen-agent-' + key, 'regen-model-' + key} & active):
            raise ValueError('Not an interrupted unobserved operation: ' + key)
        try:
            os.kill(row['pid'], 0)
        except ProcessLookupError:
            pass
        else:
            raise RuntimeError('Worker still active')
        raw = (root / 'theories' / row['theory'] / 'calls' / key / 'events.jsonl').read_bytes()
        events = [json.loads(line) for line in raw.splitlines() if line.strip()]
        if ([e.get('type') for e in events if e.get('type','').startswith('turn.')] != ['turn.started']
                or any(e.get('usage') is not None for e in events)):
            raise ValueError('Inspect model receipts before recovery')
        evidence[key] = dict(theory=row['theory'], pid=row['pid'],
                             events_sha256=hashlib.sha256(raw).hexdigest())
    return evidence


def verify_resume(root, saved, identity, packages, approval=None):
    old = saved['identity']
    if dict(identity, code=old['code']) != old:
        raise ValueError('Campaign identity changed outside code')
    path = root / 'upgrades' / 'upgrade-0001.json'
    if not approval and not path.exists() and old == identity:
        return
    src, dst = old['code'], identity['code']
    for code in (src, dst):
        if (not isinstance(code, dict) or not isinstance(code.get('files'), dict)
                or code.get('source_sha256') != digest(code['files'])):
            raise ValueError('Campaign identity changed: invalid code fingerprint')
    changed = sorted(k for k in src['files'].keys() | dst['files'].keys()
                     if src['files'].get(k) != dst['files'].get(k))
    if any(k not in ALLOWED and not k.startswith('tests/') for k in changed):
        raise ValueError('Campaign identity changed outside allowed recovery modules')
    if approval and not path.exists() and (src['source_sha256'], dst['source_sha256']) != tuple(approval[:2]):
        raise ValueError('Unapproved code transition')
    with closing(sqlite3.connect((root / 'budget.sqlite').resolve().as_uri()+'?mode=rw', uri=True)) as db:
        db.row_factory = sqlite3.Row
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='compatible_upgrade'").fetchone()
        if not exists:
            if not approval or path.exists() or not changed:
                raise ValueError('Campaign identity changed')
            if not old['limits'].get('wall_seconds') or any('tokens' in k for k in old['limits']):
                raise ValueError('Unconfirmed usage requires wall-only budget')
            tails = audit_tails(root, db, approval[2])
            heads = checkpoint(root, saved['id'], packages)
            elapsed = db.execute('SELECT sum(elapsed) FROM intervals').fetchone()[0]
            record = dict(original=digest(saved), successor=digest(identity),
                          previous_code=src, successor_code=dst, changed=changed,
                          reason='Scheduling watchdog and drain recovery', checkpoint=heads,
                          unknown=tails, charged_elapsed=elapsed)
            with db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE compatible_upgrade (record TEXT, checksum TEXT)')
                db.execute('INSERT INTO compatible_upgrade VALUES (?,?)', (json.dumps(record), digest(record)))
                for key in tails:
                    db.execute('UPDATE operations SET launch_state=?,elapsed=heartbeat-started,note=? WHERE id=?',
                               (UNKNOWN, 'interrupted: '+digest(record), key))
                db.execute("""UPDATE segments SET ended_ms=?,cutoff_ms=?,reason='interrupted',
                              disposition='charged',evidence_ref=? WHERE ended_ms IS NULL""",
                           (int(elapsed*1000), int(elapsed*1000), digest(record)))
        raw, checksum = db.execute('SELECT record,checksum FROM compatible_upgrade').fetchone()
        record = json.loads(raw)
        if (checksum != digest(record) or record['original'] != digest(saved)
                or record['successor'] != digest(dict(identity, code=record['successor_code']))):
            raise ValueError('Campaign identity changed or upgrade damaged')
        if path.exists():
            if json.loads(path.read_text()) != record:
                raise ValueError('Conflicting upgrade evidence')
        else:
            durable(path, record, immutable=True)
        second = path.with_name('upgrade-0002.json')
        previous = record['successor_code']
        if previous == dst and not second.exists():
            if approval and (src['source_sha256'], dst['source_sha256']) != tuple(approval[:2]):
                raise ValueError('Unapproved code transition')
            return
        if second.exists():
            step = json.loads(second.read_text())
            if (step['parent'] != checksum or step['successor'] != digest(identity)
                    or step['successor_code'] != dst):
                raise ValueError('Conflicting second upgrade')
            return
        if (not approval or approval[2] or tuple(approval[:2]) !=
                (previous['source_sha256'], dst['source_sha256'])):
            raise ValueError('Unapproved second code transition')
        if db.execute("SELECT 1 FROM segments WHERE ended_ms IS NULL").fetchone() or db.execute(
                "SELECT 1 FROM operations WHERE usage IS NULL AND launch_state IS NOT ?", (UNKNOWN,)).fetchone():
            raise ValueError('Second upgrade requires closed segment and no pending tails')
        changes = sorted(k for k in previous['files'].keys() | dst['files'].keys()
                         if previous['files'].get(k) != dst['files'].get(k))
        if not changes or any(k not in ALLOWED and not k.startswith('tests/') for k in changes):
            raise ValueError('Invalid second upgrade modules')
        durable(second, dict(parent=checksum, successor=digest(identity), successor_code=dst,
                             previous_code=previous, changed=changes, reason='Model progress watchdog',
                             checkpoint=checkpoint(root, saved['id'], packages)), immutable=True)
