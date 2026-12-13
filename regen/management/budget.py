"""Persistent provider receipts and campaign wall-clock accounting."""
import json
import os
import sqlite3
import threading
import time


USAGE_FIELDS = ('input_tokens', 'output_tokens', 'cached_input_tokens')


def validate_usage(usage):
    if not isinstance(usage, dict):
        raise ValueError('Invalid usage')
    values = {k: usage.get(k, 0) for k in USAGE_FIELDS}
    if any(type(n) is not int or n < 0 for n in values.values()) or values['cached_input_tokens'] > values['input_tokens']:
        raise ValueError('Invalid usage')
    return values


def utilization(wall, capacity, slots, worker_seconds, native_metrics, *,
                generation_wall=None, waiting_checker_seconds=0.0):
    busy = sum(r['execution_seconds'] for r in native_metrics)
    queued = sum(r['queue_seconds'] for r in native_metrics)
    gen_wall = wall if generation_wall is None else generation_wall
    gen_idle = (
        max(0.0, min(1.0, 1 - worker_seconds / (gen_wall * capacity)))
        if gen_wall and capacity else (0.0 if wall and capacity else None)
    )
    total_idle = (
        max(0.0, min(1.0, 1 - worker_seconds / (wall * capacity)))
        if wall and capacity else None
    )
    return {
        'worker_idle_ratio': gen_idle,
        'campaign_wall_worker_idle_ratio': total_idle,
        'checker_utilization': busy / (wall * slots) if wall and slots else None,
        'queue_ratio': queued / (busy + queued) if busy + queued else None,
        'wall_seconds': wall,
        'generation_wall_seconds': gen_wall,
        'post_generation_wall_seconds': max(0.0, (wall or 0.0) - (gen_wall or 0.0)) if wall is not None else None,
        'worker_seconds': worker_seconds,
        'worker_waiting_checker_seconds': waiting_checker_seconds,
        'native_seconds': busy,
        'queued_seconds': queued,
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
            CREATE TABLE IF NOT EXISTS operations(
                id TEXT PRIMARY KEY, theory TEXT, started REAL, heartbeat REAL, pid INTEGER,
                usage TEXT, tokens INTEGER, elapsed REAL, note TEXT);
            CREATE TABLE IF NOT EXISTS intervals(id INTEGER PRIMARY KEY, elapsed REAL);
            CREATE TABLE IF NOT EXISTS dispatch_scope(
                operation TEXT PRIMARY KEY, targets TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS native_totals(
                interval_id INTEGER PRIMARY KEY, execution_seconds REAL, queue_seconds REAL);
        """)
        op_cols = {row['name'] for row in self.db.execute('PRAGMA table_info(operations)')}
        if 'observed_usage' not in op_cols:
            self.db.execute('ALTER TABLE operations ADD COLUMN observed_usage TEXT')
        if 'waiting_checker' not in op_cols:
            self.db.execute('ALTER TABLE operations ADD COLUMN waiting_checker REAL DEFAULT 0')
        iv_cols = {row['name'] for row in self.db.execute('PRAGMA table_info(intervals)')}
        if 'generation_elapsed' not in iv_cols:
            self.db.execute('ALTER TABLE intervals ADD COLUMN generation_elapsed REAL')
        self.start_time = clock()
        self._last_tick = self.start_time
        self._gen_elapsed = 0.0
        with self.db:
            self.interval = self.db.execute('INSERT INTO intervals(id, elapsed, generation_elapsed) VALUES(NULL,0,0)').lastrowid

    def dispatch_limit_reached(self):
        if 'max_dispatches' not in self.limits:
            return False
        with self.lock:
            counted = self.db.execute(
                "SELECT count(*) FROM operations "
                "WHERE coalesce(note, '') != 'zero_output_provider_error:rate_limit_retry'"
            ).fetchone()[0]
            return counted >= self.limits['max_dispatches']

    def begin(self, key, theory):
        with self.lock, self.db:
            if self.exhausted() or self.blocked(theory) or self.dispatch_limit_reached():
                raise RuntimeError('Budget exhausted')
            now = self.clock()
            self.db.execute('INSERT INTO operations(id,theory,started,heartbeat) VALUES(?,?,?,?)',
                            (key, theory, now, now))

    def ensure_begun(self, key, theory):
        with self.lock:
            exists = self.db.execute('SELECT 1 FROM operations WHERE id=?', (key,)).fetchone()
            if exists is None:
                self.begin(key, theory)

    def heartbeat(self, key=None, pid=None, *, observed_usage=None, generation_active=None):
        with self.lock, self.db:
            now = self.clock()
            delta = max(0.0, now - self._last_tick)
            self._last_tick = now
            if generation_active is None:
                has_live_op = self.db.execute('SELECT 1 FROM operations WHERE usage IS NULL LIMIT 1').fetchone() is not None
                generation_active = bool(key) or has_live_op
            if generation_active:
                self._gen_elapsed += delta
            self.db.execute(
                'UPDATE intervals SET elapsed=?, generation_elapsed=? WHERE id=?',
                (now - self.start_time, self._gen_elapsed, self.interval),
            )
            if key:
                self.db.execute('UPDATE operations SET heartbeat=?, pid=coalesce(?,pid) WHERE id=? AND usage IS NULL',
                                (now, pid, key))
                if observed_usage is not None:
                    values = validate_usage(observed_usage)
                    row = self.db.execute('SELECT observed_usage FROM operations WHERE id=? AND usage IS NULL',
                                          (key,)).fetchone()
                    if row is None:
                        raise ValueError('No active operation for usage')
                    self._check_floor(row, values)
                    self.db.execute('UPDATE operations SET observed_usage=?, tokens=? WHERE id=?',
                                    (json.dumps(values), values['input_tokens'] + values['output_tokens'], key))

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

    def finish(self, key, usage, note='', *, targets=(), waiting_checker=0.0):
        values = validate_usage(usage)
        encoded = json.dumps(values, sort_keys=True)
        with self.lock, self.db:
            row = self.db.execute('SELECT * FROM operations WHERE id=?', (key,)).fetchone()
            if not row:
                raise ValueError('Unknown operation')
            if row['usage']:
                if row['usage'] != encoded:
                    raise ValueError('Conflicting usage')
                return False
            self._check_floor(row, values)
            self.db.execute('INSERT INTO dispatch_scope VALUES(?,?)', (key, json.dumps(sorted(set(targets)))))
            elapsed = (row['heartbeat'] if note else self.clock()) - row['started']
            self.db.execute(
                'UPDATE operations SET usage=?,tokens=?,elapsed=?,note=?,waiting_checker=? WHERE id=?',
                (encoded, values['input_tokens'] + values['output_tokens'], elapsed, note, float(waiting_checker), key),
            )
            return True

    def pending(self):
        with self.lock:
            return [dict(r) for r in self.db.execute('SELECT * FROM operations WHERE usage IS NULL')]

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
        with self.lock:
            wall = self.db.execute('SELECT sum(elapsed) FROM intervals').fetchone()[0]
            return (wall >= self.limits.get('wall_seconds', float('inf'))
                    or self.tokens() >= self.limits.get('tokens', float('inf')))

    def snapshot_native(self, metrics, workers=None, slots=None):
        rows = list(metrics)
        with self.lock, self.db:
            self.db.execute('INSERT OR REPLACE INTO native_totals VALUES(?,?,?)', (
                self.interval, sum(r['execution_seconds'] for r in rows), sum(r['queue_seconds'] for r in rows)))
            if workers is not None:
                iv = self.db.execute(
                    'SELECT sum(elapsed), sum(coalesce(generation_elapsed, elapsed)) FROM intervals'
                ).fetchone()
                wall = iv[0]
                gen_wall = iv[1]
                worker_time = self.db.execute(
                    'SELECT coalesce(sum(coalesce(elapsed,heartbeat-started)),0) FROM operations'
                ).fetchone()[0]
                waiting_checker = self.db.execute(
                    'SELECT coalesce(sum(waiting_checker),0) FROM operations'
                ).fetchone()[0]
                return utilization(
                    wall,
                    workers,
                    slots,
                    worker_time,
                    self.db.execute('SELECT * FROM native_totals').fetchall(),
                    generation_wall=gen_wall,
                    waiting_checker_seconds=waiting_checker,
                )

    def close(self):
        self.heartbeat(generation_active=False)
        self.db.close()
