"""Compact completed observations. Authoritative commits and active tasks stay untouched."""
from contextlib import closing
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import zlib

from regen.checker._runtime_io import durable
from regen.infrastructure.incremental_log import read_artifact, ObjectStore, find_root


def capacity_error(exc):
    """Recognize storage exhaustion even when a failed write was wrapped."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
            return errno.errorcode[exc.errno]
        if isinstance(exc, sqlite3.Error) and (
                getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_FULL
                or 'database or disk is full' in str(exc).lower()):
            return 'SQLITE_FULL'
        exc = exc.__cause__ or exc.__context__
    return None


def storage_paths(root, environment):
    """Track local filesystems that can fill independently of the experiment."""
    paths = {'campaign': root, 'temporary': Path(tempfile.gettempdir())}
    docker = Path('/var/lib/docker')
    if isinstance(environment, dict) and environment.get('images'):
        try:
            directory = subprocess.check_output(
                ['docker', 'info', '--format', '{{.DockerRootDir}}'],
                text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
            if Path(directory).is_absolute():
                docker = Path(directory)
        except (OSError, subprocess.SubprocessError):
            pass
    for role, path in (('docker', docker), ('containerd', Path('/var/lib/containerd'))):
        if path.is_dir():
            paths[role] = path
    return paths


def storage_usage(paths):
    devices = {}
    for role, path in paths.items():
        device = path.stat().st_dev
        if device not in devices:
            fs = os.statvfs(path)
            devices[device] = dict(roles=[], free=shutil.disk_usage(path).free,
                                   total=fs.f_blocks * fs.f_frsize,
                                   inodes=fs.f_favail if fs.f_files else None,
                                   total_inodes=fs.f_files)
        devices[device]['roles'].append(role)
    return devices


def storage_pressure(usage, limits):
    """Return byte and inode pressure for one mount, including small tmpfs mounts."""
    gib = 2 ** 30
    floor = limits.get('disk_floor_gib', 15) * gib
    critical = 8 * gib
    if 'campaign' not in usage['roles']:
        floor = min(floor, usage['total'] // 10)
        critical = min(critical, floor // 2)
    inode_floor = limits.get('disk_floor_inodes', min(10000, max(1, usage['total_inodes'] // 100)))
    inodes = usage['inodes']
    free = usage['free']
    if free <= critical or (inodes is not None and inodes <= inode_floor // 2):
        return 'stop'
    if free <= floor or (inodes is not None and inodes <= inode_floor):
        return 'pause'
    if 'campaign' in usage['roles']:
        if free <= 20 * gib or (inodes is not None and inodes <= 2 * inode_floor):
            return 'evict'
        if free <= 30 * gib:
            return 'warning'
    return 'ok'


def compress(path):
    if not path.is_file() or path.is_symlink() or not shutil.which('zstd'):
        return
    out = path.with_name(path.name + '.zst')
    with path.open('rb') as stream:
        checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        dest = Path(tmp) / 'compressed'
        subprocess.run(['zstd','-q','-o',dest,'--',path], check=True)
        with subprocess.Popen(['zstd','-dcq',dest], stdout=subprocess.PIPE) as proc:
            actual = hashlib.file_digest(proc.stdout, 'sha256').hexdigest()
        if proc.returncode or actual != checksum:
            raise ValueError('Invalid compressed log')
        with dest.open('rb') as stream:
            os.fsync(stream.fileno())
        dest.replace(out)
        durable(path.with_name(path.name+'.archive.json'),
                dict(bytes=path.stat().st_size, sha256=checksum, encoding='zstd', file=out.name))
        path.unlink()


def archived(root, relative):
    db = root / 'archive.sqlite'
    if not db.is_file():
        raise FileNotFoundError(relative)
    with closing(sqlite3.connect(db.as_uri()+'?mode=ro', uri=True)) as conn:
        row = conn.execute('SELECT hash, body FROM files JOIN blobs USING(hash) WHERE path=?',
                           (str(relative),)).fetchone()
    if row is None:
        raise FileNotFoundError(relative)
    raw = zlib.decompress(row[1])
    if hashlib.sha256(raw).digest() != row[0]:
        raise ValueError('Damaged archived evidence')
    return raw


def read_check(root, path):
    try:
        return read_artifact(path)
    except FileNotFoundError:
        value = json.loads(archived(root, path.relative_to(root)))
        if isinstance(value, dict) and '$log_format' in value:
            return ObjectStore(find_root(root)).decode(value['root'])
        return value


def compact(root, task):
    """Keep task identity and result live. Pack all immutable child evidence by content."""
    folder = root / task
    if folder.parent != root or folder.is_symlink() or folder.resolve().parent != root.resolve():
        raise ValueError('Unsafe executor path')
    children = [folder / key for key in ('checks','document-snapshot') if (folder / key).is_dir()]
    if not children:
        return
    paths = [p for child in children for p in [child, *child.rglob('*')]]
    if any(f.is_symlink() for f in paths):
        raise ValueError('Unexpected symlink in task')
    with closing(sqlite3.connect(root / 'archive.sqlite', timeout=30)) as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS blobs(hash BLOB PRIMARY KEY, body BLOB) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, hash BLOB) WITHOUT ROWID;
        ''')
        with db:
            for f in paths:
                if not f.is_file():
                    continue
                raw = f.read_bytes()
                key = hashlib.sha256(raw).digest()
                db.execute('INSERT OR IGNORE INTO blobs VALUES(?,?)', (key,zlib.compress(raw, 3)))
                db.execute('INSERT OR IGNORE INTO files VALUES(?,?)', (str(f.relative_to(root)),key))
        for f in paths:
            if f.is_file() and archived(root, f.relative_to(root)) != f.read_bytes():
                raise ValueError('Archive verification failed')
    for child in children:
        shutil.rmtree(child)


def compact_completed(c):
    # Seal can outlive its originating dispatch. Retry skipped compaction at
    # the quiescent segment boundary, with no live readers or native writers.
    if c.budget.pending() or c.scheduler.running or c.stopping.is_set():
        return
    executor = c.pool.executor
    for task, row in list(executor.records.items()):
        ws = c.workspaces.get(row.get('theory'))
        if (not ws or not getattr(ws.checker, 'shared_heaps', None)
                or row['status'] != 'completed' or not (executor.root/task/'checks').is_dir()):
            continue
        try:
            ws.checker.close_prefix()
            compact(executor.root, task)
        except (OSError, ValueError, sqlite3.Error) as exc:
            if c.handle_storage_error(exc):
                break
            c.telemetry.emit('archive_warning', ws.theory_id, error=str(exc))


def archive_dispatch(c, harness):
    ws = harness.workspace
    executor = c.pool.executor
    try:
        compress(ws.root / 'calls' / harness.session.worker_id / 'events.jsonl')
        with executor.lock:
            tasks = [k for k, r in executor.records.items() if r.get('theory') == ws.theory_id
                     and r.get('binding', {}).get('lease_epoch') == harness.session.lease_epoch
                     and r['status'] == 'completed']
        # A resident BatchWorker can still be bound to checks/000001.
        # Close it before compacting, never underneath a replacement lease.
        if tasks:
            with ws._lock:
                if ws.meta['active_worker_id'] or ws.pending_native_checks_count() or ws.meta['schedule_state']=='sealing':
                    return
                ws.checker.close_prefix()
            for task in tasks:
                compact(executor.root, task)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        c.handle_storage_error(exc)
        c.telemetry.emit('archive_warning', ws.theory_id, error=str(exc))


def restore_context(c, ws):
    """Restore only deliberately evicted caches. Never mask a missing active import."""
    from regen.checker.check_executor import CURRENT_RESOURCES
    from regen.management.imports import validate_context
    marker = ws.heaps_dir.parent / 'evicted.json'
    if not marker.is_file():
        return
    state = ws.journal.replay()
    if json.loads(marker.read_text()) != dict(revision=state['context_revision'], theory=ws.theory_id):
        raise ValueError('Stale heap eviction record')
    validate_context(ws.heaps_dir.parent, state)
    token = CURRENT_RESOURCES.set(c.pool.resources)
    try:
        result = ws.checker.build_generated_session(ws.checker.provider_closure)
        if result['verdict'] != 'green':
            raise RuntimeError('Unable to rebuild imported heap')
        marker.unlink()
        c.telemetry.emit('heap_restored', ws.theory_id)
    finally:
        CURRENT_RESOURCES.reset(token)


def evict_cold(c):
    if c.log_mode == 'debug':
        return
    with c.scheduler.lock:
        for ws in list(c.workspaces.values()):
            if not getattr(ws.checker, 'shared_heaps', None):
                continue
            with ws._lock:
                if (ws.meta['schedule_state'] != 'suspended' or ws.meta['active_worker_id']
                        or ws._migration_draining or ws._recovery_required or ws.pending_native_checks_count()
                        or ws.theory_id in c.scheduler.running.values()):
                    continue
                rev = ws.journal.replay()['context_revision']
                path = ws.root/'contexts'/str(rev)/'heaps'
                if (not rev or ws.heaps_dir != path or path.resolve() != path.absolute()
                        or not path.is_dir() or not any(path.iterdir())):
                    continue
                ws.checker.close_prefix()
                durable(path.parent/'evicted.json', dict(revision=rev, theory=ws.theory_id))
                clear_private(path)
                c.telemetry.emit('heap_evicted', ws.theory_id)


def clear_private(path):
    for child in path.iterdir():
        if child.is_symlink():
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()


def reclaim(c, ws, old_revision=None):
    """Never remove active, staged, or inherited images. Leave the mount point intact."""
    if c.log_mode == 'debug' or not getattr(ws.checker, 'shared_heaps', None) or ws._recovery_required:
        return
    with ws._lock:
        if ws.pending_native_checks_count():
            return
        if old_revision is None:
            if not (ws.meta['sealed'] or ws.meta['schedule_state'] == 'retired'):
                return
            c.pool.discard_checker(ws.checker)
            path = ws.heaps_dir
        else:
            if old_revision >= ws.journal.replay()['context_revision']:
                return
            path = ws.root / 'contexts' / str(old_revision) / 'heaps' if old_revision else ws.root/'heaps'
            if path.resolve() == ws.heaps_dir.resolve():
                return
        if (not path.is_dir() or path.name != 'heaps' or path.resolve() != path.absolute()
                or not path.is_relative_to(c.root/'theories'/ws.theory_id)):
            return
        try:
            for log in (path.parent / 'generated').glob('*build.log'):
                if log.stat().st_size > 65536:
                    compress(log)
            clear_private(path)
            c.telemetry.emit('heap_reclaimed', ws.theory_id, path=str(path))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            c.handle_storage_error(exc)
            c.telemetry.emit('heap_warning', ws.theory_id, error=str(exc))
