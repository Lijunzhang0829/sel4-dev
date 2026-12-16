"""Loss-tolerant observations. Never used to accept a proof or settle usage."""
import hashlib
import json
import os
from pathlib import Path
import queue
import sqlite3
import threading
import time
import zlib

from regen.management.storage import capacity_error

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY, segment_id INTEGER, wall_unix_ms INTEGER, charged_elapsed_ms INTEGER,
 kind TEXT, theory TEXT, dispatch_id TEXT, task_id TEXT, payload TEXT);
CREATE INDEX IF NOT EXISTS event_kind ON events(kind,seq);
CREATE TABLE IF NOT EXISTS retrieval_queries(
 query_seq INTEGER PRIMARY KEY, query_hash TEXT, entry_id TEXT, observation_ref TEXT,
 library_seq INTEGER, window_id TEXT, page INTEGER, total_matches INTEGER, returned_count INTEGER);
CREATE TABLE IF NOT EXISTS retrieval_hits(
 query_seq INTEGER, rank INTEGER, artifact_id TEXT, usage_mode INTEGER,
 PRIMARY KEY(query_seq,rank)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS query_texts(query_hash TEXT PRIMARY KEY, utf8_zlib BLOB);
CREATE TABLE IF NOT EXISTS health(segment_id INTEGER PRIMARY KEY, dropped_telemetry_events INTEGER, closed INTEGER);
"""
MODES = ('unknown','direct_local_fact','direct_imported_fact','importable_certified_fact','adapt_locally_only')


def record(db, row):
    segment, wall, charged, kind, theory, op, task, data = row
    details = data.pop('_retrieval', None)
    seq = db.execute('INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?)',
                     (segment, wall, charged, kind, theory, op, task, json.dumps(data, separators=(',', ':')))).lastrowid
    if details is None:
        return
    text, entry, observation, upper, window, page, count, hits = details
    key = None
    if text:
        raw = text.encode()
        key = hashlib.sha256(raw).hexdigest()
        db.execute('INSERT OR IGNORE INTO query_texts VALUES(?,?)', (key, zlib.compress(raw)))
    db.execute('INSERT INTO retrieval_queries VALUES(?,?,?,?,?,?,?,?,?)',
               (seq, key, entry, json.dumps(observation), upper, window, page, count, len(hits)))
    db.executemany('INSERT INTO retrieval_hits VALUES(?,?,?,?)',
                   ((seq, rank, aid, MODES.index(mode) if mode in MODES else 0)
                    for rank, (aid, mode) in enumerate(hits, 1)))


class Telemetry:
    def __init__(self, root, budget):
        self.root, self.budget = root, budget
        self.path = root / 'telemetry.sqlite'
        self.queue = queue.Queue(8192)
        self.dropped = 0
        self.next_sample = 0
        self.storage_full = False
        self.thread = threading.Thread(target=self._writer, daemon=True)
        self.thread.start()

    def emit(self, kind, theory=None, op=None, task=None, **fields):
        try:
            self.queue.put_nowait((*self.budget.stamp(), kind, theory, op, task, fields))
        except queue.Full:
            self.dropped += 1

    def tool(self, harness, action, params, resp, elapsed_ms, chars):
        data = resp.get('data') or {}
        if not isinstance(data, dict):
            data = {}
        fields = dict(action=action, ok=resp.get('ok'), elapsed_ms=elapsed_ms, chars=chars,
                      error=resp.get('error_type'), epoch=harness.session.lease_epoch)
        for key in ('entry_id','helper_id','artifact_id','intended_consumers','waiting_for_theories',
                    'waiting_for_artifacts','wait_mode','request_id','ack','purpose','page_size'):
            if key in params:
                fields[key] = params[key]
        if action in ('lib_query','lib_new_since') and resp.get('ok'):
            hits = [(c.get('artifact_id'), c.get('usage_mode')) for c in data.get('cards', ())]
            fields['_retrieval'] = (params.get('candidate_statement'), params.get('entry_id'),
                params.get('observation_ref'), data.get('upper_seq', data.get('library_seq')),
                data.get('window_id'), data.get('page', 1), data.get('total_in_window'), hits)
            fields.update(query_source=data.get('query_source'), policy=harness.policy, ranked_count=data.get('total'), cursor=data.get('cursor_advanced_to'),
                          context_revision=data.get('context_revision'), has_more=bool(data.get('next_page')))
        task = data.get('task_id') or params.get('task_id')
        if action == 'check_probe':
            fields.update(target_entry_id=params.get('target_entry_id'), status=data.get('status'),
                          source_sha256=data.get('source_sha256'), wall_ms=data.get('wall_ms'))
        if action in ('request_import', 'import_status'):
            task = data.get('job_id')
            fields.update(request_id=data.get('request_id', params.get('request_id')),
                          provider=params.get('provider_theory', data.get('provider')),
                          status=data.get('status'), stage=data.get('stage'),
                          context_revision=data.get('context_revision'))
        if action == 'wait_check':
            fields.update(new_green=data.get('new_green'), status=data.get('task_status'),
                          stage=data.get('stage'), line=data.get('line'))
        self.emit('tool', harness.workspace.theory_id, harness.session.worker_id,
                  task if isinstance(task, str) else None, **fields)

    def observe(self, kind, theory=None, operation=None):
        from regen.checker._runtime_io import observe_checker_events
        from uuid import uuid4
        task = kind + '-' + uuid4().hex
        def receive(event, fields):
            if event in ('native_slot_acquired','native_slot_released','native_queued',
                         'native_request_started','native_request_finished'):
                self.emit('native', theory, operation, task, event=event, task_kind=kind,
                          details={k:fields[k] for k in ('queue_seconds','elapsed_seconds','outcome','request_id','memory_units')
                                   if k in fields})
        return observe_checker_events(receive)

    def sample(self, campaign):
        if time.monotonic() < self.next_sample:
            return
        self.next_sample = time.monotonic() + 60
        try:
            fs = os.statvfs(self.root)
            mem = dict((l.split(':')[0], int(l.split()[1])) for l in Path('/proc/meminfo').read_text().splitlines())
            cpu = list(map(int, Path('/proc/stat').read_text().splitlines()[0].split()[1:9]))
            resources = campaign.pool.resources
            with resources.condition:
                counts = dict(active=len(resources.active), queued=len(resources.queue), residents=len(resources.residents),
                              active_memory_units=resources.active_memory_units)
            with campaign.scheduler.lock:
                ready = len(list(campaign.scheduler.candidates()))
            self.emit('sample', free=fs.f_bavail * fs.f_frsize, inodes=fs.f_favail, cpu_ticks=cpu,
                      storage=campaign.storage_devices,
                      available_kib=mem['MemAvailable'], workers=len(campaign.scheduler.running), ready=ready, **counts)
        except (OSError, ValueError, KeyError):
            self.dropped += 1

    def _writer(self):
        try:
            db = sqlite3.connect(self.path, timeout=5)
        except sqlite3.Error as exc:
            if capacity_error(exc):
                self.storage_full = True
                return
            raise
        try:
            db.executescript(SCHEMA)
            with db:
                db.execute('INSERT INTO health VALUES(?,0,0)', (self.budget.interval,))
            done = False
            while not done:
                rows = []
                until = time.monotonic() + 1
                while len(rows) < 512:
                    try:
                        row = self.queue.get(timeout=max(0, until - time.monotonic()))
                    except queue.Empty:
                        break
                    if row is None:
                        done = True
                        break
                    rows.append(row)
                if not rows and not done:
                    continue
                try:
                    with db:
                        for row in rows:
                            record(db, row)
                        db.execute('UPDATE health SET dropped_telemetry_events=?,closed=? WHERE segment_id=?',
                                   (self.dropped, done, self.budget.interval))
                except (sqlite3.Error, TypeError, ValueError, AttributeError) as exc:
                    if capacity_error(exc):
                        self.storage_full = True
                    self.dropped += len(rows)
        except sqlite3.Error as exc:
            if not capacity_error(exc):
                raise
            self.storage_full = True
        finally:
            db.close()

    def close(self):
        while self.thread.is_alive():
            try:
                self.queue.put(None, timeout=1)
                break
            except queue.Full:
                continue
        self.thread.join()
