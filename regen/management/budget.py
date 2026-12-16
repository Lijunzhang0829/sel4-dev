"""Persistent provider receipts and campaign wall-clock accounting."""
import json
import os
import sqlite3
import threading
import time


USAGE_FIELDS = ('input_tokens', 'output_tokens', 'cached_input_tokens')
NON_DISPATCH_NOTES = (
    'zero_output_provider_error:rate_limit_retry',
    'Worker did not start',
)


def validate_usage(usage):
    if not isinstance(usage, dict):
        raise ValueError('Invalid usage')
    values = {k: usage.get(k, 0) for k in USAGE_FIELDS}
    if any(type(n) is not int or n < 0 for n in values.values()) or values['cached_input_tokens'] > values['input_tokens']:
        raise ValueError('Invalid usage')
    return values


def utilization(wall, capacity, slots, worker_seconds, native_metrics, *,
                generation_wall=None, waiting_checker_seconds=0.0,
                seal_verify_wall=None, background_seal_seconds=0.0,
                final_verification_seconds=0.0):
    busy = sum(r['execution_seconds'] for r in native_metrics)
    queued = sum(r['queue_seconds'] for r in native_metrics)
    gen_wall = wall if generation_wall is None else generation_wall
    gen_idle = (
        max(0.0, min(1.0, 1 - worker_seconds / (gen_wall * capacity)))
        if gen_wall and capacity else None
    )
    total_idle = (
        max(0.0, min(1.0, 1 - worker_seconds / (wall * capacity)))
        if wall and capacity else None
    )
    non_gen_wall = max(0.0, (wall or 0.0) - (gen_wall or 0.0)) if wall is not None else None
    seal_and_verify = (
        seal_verify_wall
        if seal_verify_wall is not None
        else (background_seal_seconds + final_verification_seconds)
    )
    return {
        'worker_idle_ratio': gen_idle,
        'campaign_wall_worker_idle_ratio': total_idle,
        'checker_utilization': busy / (wall * slots) if wall and slots else None,
        'queue_ratio': queued / (busy + queued) if busy + queued else None,
        'wall_seconds': wall,
        'generation_wall_seconds': gen_wall,
        'post_generation_wall_seconds': non_gen_wall,
        'sealing_and_verification_wall_seconds': seal_and_verify,
        'background_seal_seconds': background_seal_seconds,
        'final_verification_seconds': final_verification_seconds,
        'worker_seconds': worker_seconds,
        'worker_waiting_checker_seconds': waiting_checker_seconds,
        'native_seconds': busy,
        'native_checker_execution_seconds': busy,
        'queued_seconds': queued,
        'native_checker_queue_seconds': queued,
    }


class Budget:
    def __init__(self, root, limits, clock=time.monotonic):
        self.clock = clock
        self.limits = limits
        self.lock = threading.RLock()
        self.db = sqlite3.connect(root / 'budget.sqlite', check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS segments(
                id INTEGER PRIMARY KEY, wall_unix_ms INTEGER, start_ms INTEGER, cutoff_ms INTEGER,
                ended_ms INTEGER, reason TEXT, disposition TEXT DEFAULT 'charged', evidence_ref TEXT);
            CREATE TABLE IF NOT EXISTS turn_receipts(
                operation_id TEXT, turn_seq INTEGER, segment_id INTEGER, wall_unix_ms INTEGER,
                charged_elapsed_ms INTEGER, input_tokens INTEGER, cached_input_tokens INTEGER,
                output_tokens INTEGER, reasoning_tokens INTEGER, receipt_hash TEXT,
                PRIMARY KEY(operation_id,turn_seq));
            CREATE TABLE IF NOT EXISTS operations(
                id TEXT PRIMARY KEY, theory TEXT, started REAL, heartbeat REAL, pid INTEGER,
                usage TEXT, tokens INTEGER, elapsed REAL, note TEXT);
            CREATE TABLE IF NOT EXISTS intervals(id INTEGER PRIMARY KEY, elapsed REAL);
            CREATE TABLE IF NOT EXISTS dispatch_scope(
                operation TEXT PRIMARY KEY, targets TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS native_totals(
                interval_id INTEGER PRIMARY KEY, execution_seconds REAL, queue_seconds REAL);
            CREATE TABLE IF NOT EXISTS phase_totals(
                phase TEXT PRIMARY KEY, seconds REAL NOT NULL);
        """)
        op_cols = {row['name'] for row in self.db.execute('PRAGMA table_info(operations)')}
        if 'observed_usage' not in op_cols:
            self.db.execute('ALTER TABLE operations ADD COLUMN observed_usage TEXT')
        if 'waiting_checker' not in op_cols:
            self.db.execute('ALTER TABLE operations ADD COLUMN waiting_checker REAL DEFAULT 0')
        if 'launch_state' not in op_cols:
            # Old rows do not prove that a subprocess was never launched.
            self.db.execute("ALTER TABLE operations ADD COLUMN launch_state TEXT DEFAULT 'unknown'")
        self.db.execute('''CREATE TABLE IF NOT EXISTS rate_limit_decisions(
            operation TEXT PRIMARY KEY REFERENCES operations(id), decision TEXT NOT NULL)''')
        iv_cols = {row['name'] for row in self.db.execute('PRAGMA table_info(intervals)')}
        if 'generation_elapsed' not in iv_cols:
            self.db.execute('ALTER TABLE intervals ADD COLUMN generation_elapsed REAL')
        if 'seal_verify_elapsed' not in iv_cols:
            self.db.execute('ALTER TABLE intervals ADD COLUMN seal_verify_elapsed REAL')
        self.start_time = clock()
        self._last_tick = self.start_time
        self._gen_elapsed = 0.0
        self._seal_verify_elapsed = 0.0
        self._phase = 'idle'
        self._campaign_gen_active = False
        self._campaign_seal_verify_active = False
        with self.db:
            self.interval = self.db.execute(
                'INSERT INTO intervals(id, elapsed, generation_elapsed, seal_verify_elapsed) VALUES(NULL,0,0,0)'
            ).lastrowid

        self.offset = self.db.execute('SELECT coalesce(sum(elapsed),0) FROM intervals').fetchone()[0]

    def stamp(self):
        return self.interval, time.time_ns() // 1000000, int(1000 * (self.offset + self.clock() - self.start_time))

    def open_segment(self):
        segment, wall, _ = self.stamp()
        with self.lock, self.db:
            self.db.execute("UPDATE segments SET disposition='pending_review',reason='interrupted' "
                            "WHERE ended_ms IS NULL AND id < ?", (segment,))
            self.db.execute('INSERT INTO segments(id,wall_unix_ms,start_ms) VALUES(?,?,?)',
                            (segment, wall, int(self.offset * 1000)))

    def close_segment(self, cutoff, reason):
        with self.lock, self.db:
            self.db.execute('UPDATE segments SET cutoff_ms=?,ended_ms=?,reason=? WHERE id=?',
                            (cutoff, self.stamp()[2], reason, self.interval))

    def _has_live_operation_locked(self):
        return self.db.execute(
            "SELECT 1 FROM operations WHERE usage IS NULL AND launch_state IS NOT 'interrupted_usage_unknown' LIMIT 1"
        ).fetchone() is not None

    def _recompute_phase_locked(self):
        if self._campaign_gen_active or self._has_live_operation_locked():
            self._phase = 'generation'
        elif self._campaign_seal_verify_active:
            self._phase = 'seal_verify'
        else:
            self._phase = 'idle'

    def _advance_clock_locked(self, now=None):
        """Integrate [self._last_tick, now] using the phase active DURING that interval."""
        if now is None:
            now = self.clock()
        delta = max(0.0, now - self._last_tick)
        self._last_tick = now
        if self._phase == 'generation':
            self._gen_elapsed += delta
        elif self._phase == 'seal_verify':
            self._seal_verify_elapsed += delta
        self.db.execute(
            'UPDATE intervals SET elapsed=?, generation_elapsed=?, seal_verify_elapsed=? WHERE id=?',
            (now - self.start_time, self._gen_elapsed, self._seal_verify_elapsed, self.interval),
        )
        return now

    def record_phase_duration(self, phase: str, seconds: float):
        dt = max(0.0, float(seconds))
        with self.lock, self.db:
            self._advance_clock_locked()
            self.db.execute(
                'INSERT INTO phase_totals(phase, seconds) VALUES(?, ?) '
                'ON CONFLICT(phase) DO UPDATE SET seconds = phase_totals.seconds + excluded.seconds',
                (phase, dt),
            )

    def phase_duration(self, phase: str) -> float:
        with self.lock:
            row = self.db.execute('SELECT seconds FROM phase_totals WHERE phase=?', (phase,)).fetchone()
            return float(row[0]) if row else 0.0

    def dispatch_limit_reached(self):
        if 'max_dispatches' not in self.limits:
            return False
        with self.lock:
            placeholders = ','.join('?' for _ in NON_DISPATCH_NOTES)
            counted = self.db.execute(
                f"SELECT count(*) FROM operations WHERE coalesce(note, '') NOT IN ({placeholders})",
                NON_DISPATCH_NOTES,
            ).fetchone()[0]
            return counted >= self.limits['max_dispatches']

    def begin(self, key, theory, *, reservation=False):
        with self.lock, self.db:
            now = self._advance_clock_locked()
            if self.exhausted() or self.blocked(theory) or self.dispatch_limit_reached():
                raise RuntimeError('Budget exhausted')
            self.db.execute('INSERT INTO operations(id,theory,started,heartbeat,launch_state) VALUES(?,?,?,?,?)',
                            (key, theory, now, now, 'reserved' if reservation else 'unknown'))
            self._recompute_phase_locked()

    def ensure_begun(self, key, theory):
        with self.lock:
            exists = self.db.execute('SELECT 1 FROM operations WHERE id=?', (key,)).fetchone()
            if exists is None:
                self.begin(key, theory, reservation=True)

    def mark_launching(self, key):
        # Commit before Popen. A missing PID after this point proves nothing.
        with self.lock, self.db:
            changed = self.db.execute(
                "UPDATE operations SET launch_state='launching' WHERE id=? AND usage IS NULL "
                "AND launch_state='reserved' AND pid IS NULL AND observed_usage IS NULL", (key,))
            if changed.rowcount != 1:
                raise RuntimeError('Worker launch requires an unused reservation')

    def release_reservations(self):
        # Only the coordinator holding the Campaign lock calls this on restart.
        for op in self.pending():
            if op['launch_state'] == 'reserved':
                self.abort_unstarted(op['id'])

    def rate_limit_decisions(self):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute(
                'SELECT decision FROM rate_limit_decisions ORDER BY rowid')]

    def abort_unstarted(self, key, note='Worker did not start', *, spawn_failed=False):
        """Close a reserved operation at zero cost ONLY if no process or usage ever started."""
        with self.lock, self.db:
            self._advance_clock_locked()
            row = self.db.execute('SELECT * FROM operations WHERE id=?', (key,)).fetchone()
            if (not row or row['usage'] is not None
                    or row['launch_state'] != ('launching' if spawn_failed else 'reserved')
                    or row['pid'] is not None or row['observed_usage'] is not None):
                return False
            encoded = json.dumps(validate_usage({}), sort_keys=True)
            self.db.execute('INSERT OR IGNORE INTO dispatch_scope VALUES(?,?)', (key, '[]'))
            self.db.execute(
                'UPDATE operations SET launch_state="settled",usage=?,tokens=0,elapsed=0.0,note=?,waiting_checker=0.0 WHERE id=?',
                (encoded, note, key),
            )
            self._recompute_phase_locked()
            return True

    def heartbeat(self, key=None, pid=None, *, observed_usage=None, turn=None,
                  generation_active=None, seal_verify_active=None):
        with self.lock, self.db:
            now = self._advance_clock_locked()
            if generation_active is not None:
                self._campaign_gen_active = bool(generation_active)
            if seal_verify_active is not None:
                self._campaign_seal_verify_active = bool(seal_verify_active)
            if key:
                if self.db.execute("SELECT 1 FROM operations WHERE id=? AND launch_state='interrupted_usage_unknown'", (key,)).fetchone():
                    raise ValueError('Closed interrupted operation')
                self.db.execute('UPDATE operations SET heartbeat=?, pid=coalesce(?,pid) WHERE id=? AND usage IS NULL',
                                (now, pid, key))
                if pid is not None:
                    self.db.execute("UPDATE operations SET launch_state='started' WHERE id=? AND usage IS NULL", (key,))
                if observed_usage is not None:
                    values = validate_usage(observed_usage)
                    row = self.db.execute('SELECT observed_usage FROM operations WHERE id=? AND usage IS NULL',
                                          (key,)).fetchone()
                    if row is None:
                        raise ValueError('No active operation for usage')
                    self._check_floor(row, values)
                    if turn is not None:
                        import hashlib
                        seq, raw = turn
                        delta = validate_usage(raw)
                        before = json.loads(row['observed_usage'] or '{}')
                        if any(values[k] != before.get(k, 0) + delta[k] for k in USAGE_FIELDS):
                            raise ValueError('Turn does not reconcile with operation')
                        reason = raw.get('reasoning_output_tokens', raw.get('reasoning_tokens'))
                        checksum = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()
                        self.db.execute('INSERT INTO turn_receipts VALUES(?,?,?,?,?,?,?,?,?,?)',
                            (key, seq, *self.stamp(), delta['input_tokens'], delta['cached_input_tokens'],
                             delta['output_tokens'], reason if type(reason) is int else None, checksum))
                    self.db.execute('UPDATE operations SET observed_usage=?, tokens=? WHERE id=?',
                                    (json.dumps(values), values['input_tokens'] + values['output_tokens'], key))
            self._recompute_phase_locked()

    @staticmethod
    def _check_floor(row, values):
        if row['observed_usage']:
            observed = json.loads(row['observed_usage'])
            if any(values[k] < observed[k] for k in USAGE_FIELDS):
                raise ValueError('Usage below already observed receipts')

    def warnings(self, theory, current):
        if not {'dispatch_soft_tokens', 'theory_soft_tokens'} & self.limits.keys():
            return []
        amounts = {'dispatch_soft_tokens': current, 'theory_soft_tokens': self.tokens(theory)}
        return [name for name, value in amounts.items() if value >= self.limits.get(name, float('inf'))]

    def attribution(self):
        # Charge a dispatch once. Multi-target work stays in a shared bucket.
        per_spec = {}
        shared = 0
        with self.lock:
            for row in self.db.execute('SELECT tokens,targets FROM operations LEFT JOIN dispatch_scope '
                                       'ON operations.id=dispatch_scope.operation WHERE tokens IS NOT NULL'):
                targets = json.loads(row['targets'] or '[]')
                if len(targets) == 1:
                    spec = targets[0]
                    per_spec[spec] = per_spec.get(spec, 0) + row['tokens']
                else:
                    shared += row['tokens']
        return {'single_spec_dispatch_tokens': per_spec, 'shared_or_unattributed_tokens': shared}

    def finish(self, key, usage, note='', *, targets=(), waiting_checker=0.0, rate_limit=None):
        values = validate_usage(usage)
        encoded = json.dumps(values, sort_keys=True)
        with self.lock, self.db:
            now = self._advance_clock_locked()
            row = self.db.execute('SELECT * FROM operations WHERE id=?', (key,)).fetchone()
            if not row:
                raise ValueError('Unknown operation')
            if row['launch_state'] == 'interrupted_usage_unknown' and not note.strip():
                raise ValueError('Late usage correction requires evidence')
            if row['usage']:
                if row['usage'] != encoded:
                    raise ValueError('Conflicting usage')
                return False
            self._check_floor(row, values)
            if rate_limit is not None:
                if rate_limit['operation'] != key or rate_limit['theory'] != row['theory']:
                    raise ValueError('Invalid rate-limit operation binding')
                self.db.execute('INSERT INTO rate_limit_decisions VALUES(?,?)',
                                (key, json.dumps(rate_limit, allow_nan=False)))
            self.db.execute('INSERT INTO dispatch_scope VALUES(?,?)', (key, json.dumps(sorted(set(targets)))))
            elapsed = (row['heartbeat'] if note else now) - row['started']
            self.db.execute(
                'UPDATE operations SET launch_state="settled",usage=?,tokens=?,elapsed=?,note=?,waiting_checker=? WHERE id=?',
                (encoded, values['input_tokens'] + values['output_tokens'], elapsed, note, float(waiting_checker), key),
            )
            self._recompute_phase_locked()
            return True

    def interrupt_stalled(self, key, *, reason='worker stalled'):
        """Preserve all observed receipts. Only wall-only runs may carry unknown tails."""
        with self.lock, self.db:
            if not self.limits.get('wall_seconds') or any('tokens' in k for k in self.limits):
                return False
            changed = self.db.execute(
                "UPDATE operations SET launch_state='interrupted_usage_unknown', "
                "elapsed=heartbeat-started,note=? "
                "WHERE id=? AND launch_state='started' AND usage IS NULL", (reason + ': usage tail unknown', key))
            self._recompute_phase_locked()
            return changed.rowcount == 1

    def unknown_usage(self):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT id,theory,note FROM operations WHERE launch_state='interrupted_usage_unknown' ORDER BY id")]

    def pending(self):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT * FROM operations WHERE usage IS NULL AND launch_state IS NOT 'interrupted_usage_unknown'")]

    def close_tail(self, key, usage, note):
        if not note.strip():
            raise ValueError('Missing recovery evidence')
        for row in self.pending():
            if row['id'] == key and row['pid']:
                try:
                    os.kill(row['pid'], 0)
                except ProcessLookupError:
                    continue
                raise RuntimeError('Worker PID still active')
        return self.finish(key, usage, note)

    def has_operation(self, theory):
        with self.lock:
            return self.db.execute('SELECT 1 FROM operations WHERE theory=? LIMIT 1', (theory,)).fetchone() is not None

    def usage(self, theory=None):
        with self.lock:
            rows = self.db.execute('SELECT coalesce(usage,observed_usage) FROM operations WHERE tokens IS NOT NULL '
                                   'AND (? IS NULL OR theory=?)',
                                   (theory, theory))
            values = [json.loads(row[0]) for row in rows]
            return {k: sum(v[k] for v in values) for k in ('input_tokens', 'output_tokens', 'cached_input_tokens')}

    def tokens(self, theory=None):
        with self.lock:
            return self.db.execute('SELECT coalesce(sum(tokens),0) FROM operations WHERE (? IS NULL OR theory=?)',
                                   (theory, theory)).fetchone()[0]

    def blocked(self, theory):
        return self.tokens(theory) >= self.limits.get('theory_tokens', float('inf'))

    def exhausted(self):
        with self.lock, self.db:
            self._advance_clock_locked()
            wall = self.db.execute('SELECT sum(elapsed) FROM intervals').fetchone()[0]
            return (wall >= self.limits.get('wall_seconds', float('inf'))
                    or self.tokens() >= self.limits.get('tokens', float('inf')))

    def snapshot_native(self, metrics, workers=None, slots=None):
        rows = list(metrics)
        with self.lock, self.db:
            self._advance_clock_locked()
            self.db.execute('INSERT OR REPLACE INTO native_totals VALUES(?,?,?)', (
                self.interval, sum(r['execution_seconds'] for r in rows), sum(r['queue_seconds'] for r in rows)))
            if workers is not None:
                iv = self.db.execute(
                    'SELECT sum(elapsed), sum(coalesce(generation_elapsed, 0)), '
                    'sum(coalesce(seal_verify_elapsed, 0)) FROM intervals'
                ).fetchone()
                wall = iv[0]
                gen_wall = iv[1]
                seal_verify_wall = iv[2]
                worker_time = self.db.execute(
                    'SELECT coalesce(sum(coalesce(elapsed,heartbeat-started)),0) FROM operations'
                ).fetchone()[0]
                waiting_checker = self.db.execute(
                    'SELECT coalesce(sum(waiting_checker),0) FROM operations'
                ).fetchone()[0]
                bg_seal = self.phase_duration('background_seal')
                final_verify = self.phase_duration('final_verification')
                return utilization(
                    wall,
                    workers,
                    slots,
                    worker_time,
                    self.db.execute('SELECT * FROM native_totals').fetchall(),
                    generation_wall=gen_wall,
                    waiting_checker_seconds=waiting_checker,
                    seal_verify_wall=seal_verify_wall,
                    background_seal_seconds=bg_seal,
                    final_verification_seconds=final_verify,
                )

    def close(self):
        self.heartbeat(generation_active=False, seal_verify_active=False)
        self.db.close()
