"""Build or verify the default Arch search projection before campaign timing."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

if __package__:
    from . import foundation
else:
    import foundation


HERE = Path(__file__).resolve().parent
DB = "base.sqlite"
META = "active.json"


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def environment(assets: Path | None, image: str | None) -> str:
    """Host and isolated runner use the same content key, independent of mount paths."""
    if image is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("Expected pinned PM_IMAGE_DIGEST")
    heaps = assets/"heaps" if assets else Path("/parent-heaps")
    semantic = assets/"semantic-base" if assets else Path("/semantic-base")
    isabelle = assets/"isabelle" if assets else Path("/workspace/verification/isabelle")
    files = {"export": HERE/"export_facts.ML",
             "isabelle": isabelle/"bin/isabelle", "semantic/ROOT": semantic/"ROOT"}
    files.update({"semantic/" + str(p.relative_to(semantic)): p for p in semantic.rglob("*.thy")})
    files.update({"heaps/" + str(p.relative_to(heaps)): p for p in heaps.glob("*/*")
                  if p.is_file() and not p.suffix})
    if not any(k.startswith("heaps/") and k.endswith("/Semantic_Base") for k in files):
        raise ValueError("Missing frozen Semantic_Base parent")
    # Unpinned development runs can build locally but cannot borrow a prior index.
    key = dict(image=image or "unbound-" + os.urandom(32).hex(), arch="ARM", schema=foundation.SCHEMA,
               files={k: sha(v) for k, v in files.items()})
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()


def verified(folder, env):
    db = folder / DB
    try:
        if any(p.is_symlink() or not p.is_file() for p in (folder / META, db)):
            return None
        meta = json.loads((folder / META).read_bytes())
        if (not isinstance(meta, dict) or meta.get("environment") != env or
                meta.get("size") != db.stat().st_size or meta.get("sha256") != sha(db)):
            return None
        with closing(foundation.connect(db, env)):
            return {field: meta[field] for field in ("environment", "size", "sha256")}
    except (ValueError, OSError, sqlite3.Error):
        return None


def prepare(folder, env, export, seed=None):
    """One launcher, before any agents. Publish the verified database before its pointer."""
    folder.mkdir(parents=True, exist_ok=True)
    if folder.is_symlink():
        raise ValueError("Unexpected foundation directory link")
    current = verified(folder, env)
    if current:
        return "local", current
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        tmp = Path(tmp)
        db = tmp / DB
        meta = verified(seed, env) if seed else None
        if meta:
            source = "seed"
            shutil.copyfile(seed / DB, db)
            if sha(db) != meta["sha256"]:
                raise ValueError("Foundation seed changed during copy")
        else:
            source = "export"
            tsv = tmp / "facts.tsv"
            export(tsv)
            foundation.build(tsv, db, env)
            with closing(foundation.connect(db, env)):
                meta = dict(environment=env, size=db.stat().st_size, sha256=sha(db))
        pointer = tmp / META
        pointer.write_text(json.dumps(meta) + "\n")
        for p in (db, pointer):
            p.chmod(0o444)
            p.replace(folder / p.name)
        return source, meta


def native_export(tsv):
    # Use the same admission gate as an ordinary Probe. No resident or lane is kept.
    subprocess.run(["/task/bin/isabelle", "process", "-d", "/sel4-project/verification/l4v",
                    "-d", "/semantic-base", "-l", "Semantic_Base", "-o", "threads=2",
                    "-o", "quick_and_dirty=false", "-o", "parallel_proofs=0",
                    "-e", (HERE / "export_facts.ML").read_text()],
                   cwd=tsv.parent, stdout=sys.stderr, check=True,
                   env={**os.environ, "PM_SERVICE": "probe-index", "PM_FACT_EXPORT": str(tsv)})


def isolated_export(tsv, assets, image):
    # Reuse the offline checker entrypoint. Only the script, settings and frozen assets
    # are inputs. The container sees no campaign transcript, selected proofs or secrets.
    sys.path.insert(0, str(HERE.parent))
    from offline_reuse.native import SHELL
    code, output = tsv.parent/"code", tsv.parent/"output"
    code.mkdir()
    output.mkdir()
    launch = (HERE.parent/"task/launch.sh").read_text()
    (code/"settings").write_text(launch[launch.index("ML_OPTIONS="):launch.index("\nSETTINGS\n")] + "\n")
    shutil.copyfile(HERE/"export_facts.ML", code/"check.ML")
    args = ["docker", "run", "--rm", "--pull=never", "--network", "none",
            "--memory", "14g", "--memory-swap", "14g", "--cpus", "3", "--pids-limit", "512"]
    for path, mount in [(code, "/code"), (assets/"isabelle", "/workspace/verification/isabelle"),
                        (assets/"l4v", "/sel4-project/verification/l4v"),
                        (assets/"semantic-base", "/semantic-base"), (assets/"heaps", "/parent-heaps")]:
        args += ["-v", f"{path.resolve(strict=True)}:{mount}:ro"]
    subprocess.run(args + ["-v", f"{output.resolve()}:/export:rw", "-e", "PM_FACT_EXPORT=/export/facts.tsv",
                           image, "bash", "-c", SHELL], stdout=sys.stderr, check=True)
    (output/"facts.tsv").replace(tsv)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--assets", type=Path)
    cli.add_argument("--image")
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    start = time.monotonic()
    if any(vars(args).values()):
        if not all(vars(args).values()):
            cli.error("For offline preparation supply --assets, --image and --output together")
        source, meta = prepare(args.output, environment(args.assets, args.image),
                               lambda tsv: isolated_export(tsv, args.assets, args.image))
    else:
        env = environment(None, os.getenv("PM_IMAGE_DIGEST"))
        source, meta = prepare(HERE/"state/foundation", env, native_export, Path("/foundation-cache"))
    print(json.dumps(dict(**meta, source=source, seconds=round(time.monotonic() - start, 3))))


if __name__ == "__main__":
    main()
