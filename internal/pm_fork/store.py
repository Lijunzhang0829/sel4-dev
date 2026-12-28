"""Private, transactional, content-addressed storage for stopped experiment trees."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import zlib


def require(ok, why):
    if not ok:
        raise ValueError(why)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


@contextmanager
def store(folder, *, write=False):
    folder = Path(folder).resolve()
    if write:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(folder.stat().st_uid == os.getuid() and not folder.stat().st_mode & 0o077,
            "Snapshots contain private sessions. Use a dedicated mode 0700 directory")
    path = folder / "objects.sqlite"
    require(not path.is_symlink(), "Linked object store")
    db = sqlite3.connect(path.as_uri() + ("?mode=rwc" if write else "?mode=ro"), uri=True, timeout=60)
    try:
        with db:
            if write:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS objects (id TEXT PRIMARY KEY, body BLOB) WITHOUT ROWID")
                db.execute("CREATE TABLE IF NOT EXISTS snapshots (id TEXT PRIMARY KEY, body BLOB) WITHOUT ROWID")
            yield db
    finally:
        db.close()


def put(db, paths, metadata):
    """Publish only at commit. Independent chunks deduplicate append-only logs and large heaps."""
    files = {}
    before = db.total_changes
    for name, p in paths:
        require(name not in files, "Duplicate path")
        st = p.lstat()
        if stat.S_ISLNK(st.st_mode):
            files[name] = {"link": os.readlink(p)}
            continue
        folder = stat.S_ISDIR(st.st_mode)
        require(folder or stat.S_ISREG(st.st_mode), f"Unsupported file {name}")
        item = files[name] = dict(mode=st.st_mode & 0o777, time=st.st_mtime_ns)
        if folder:
            continue
        item["blocks"] = []
        with p.open("rb") as stream:
            for raw in iter(lambda: stream.read(1 << 20), b""):
                key = digest(raw)
                if not db.execute("SELECT 1 FROM objects WHERE id=?", (key,)).fetchone():
                    db.execute("INSERT INTO objects VALUES (?,?)", (key, zlib.compress(raw, 1)))
                item["blocks"].append(key)
        require(st.st_ctime_ns == p.lstat().st_ctime_ns, f"Changed during snapshot: {name}")
    added = db.total_changes - before
    manifest = encode(dict(schema=1, metadata=metadata, files=files))
    identity = digest(manifest)
    db.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?)", (identity, zlib.compress(manifest, 1)))
    return dict(snapshot=identity, paths=len(files), new_blocks=added)


def unpack(key, body):
    data = zlib.decompress(body)
    require(digest(data) == key, f"Corrupt snapshot or block {key}")
    return data


def read(db, key):
    row = db.execute("SELECT body FROM snapshots WHERE id=?", (key,)).fetchone()
    require(row, "Unknown snapshot")
    result = json.loads(unpack(key, row[0]))
    require(result['schema'] == 1, "Unsupported snapshot format")
    return result


def entries(db):
    for key, in db.execute("SELECT id FROM snapshots"):
        yield key, read(db, key)["metadata"]


def materialize(db, manifest, dest):
    """Only use an empty, private scratch directory. Never link mutable objects."""
    require(not any(dest.iterdir()), "Destination must be empty")
    links = []
    folders = []
    for name, item in manifest["files"].items():
        rel = Path(name)
        require(not rel.is_absolute() and '..' not in rel.parts and rel.parts, "Unsafe path")
        p = dest / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if "link" in item:
            links.append((p, item['link']))
        elif "blocks" not in item:
            p.mkdir(exist_ok=True)
            folders.append((p, item))
        else:
            with p.open('xb') as f:
                for k in item['blocks']:
                    row = db.execute('SELECT body FROM objects WHERE id=?', (k,)).fetchone()
                    require(row, f"Missing block {k}")
                    f.write(unpack(k, row[0]))
            p.chmod(item['mode'])
            os.utime(p, ns=(item['time'], item['time']))
    for p, target in links:
        require(not Path(target).is_absolute(), "Absolute links are not portable")
        p.symlink_to(target)
    for p, _ in links:
        require(p.resolve().is_relative_to(dest), "External snapshot link")
    for p, item in reversed(folders):
        p.chmod(item['mode'] | 0o700)
        os.utime(p, ns=(item['time'], item['time']))
