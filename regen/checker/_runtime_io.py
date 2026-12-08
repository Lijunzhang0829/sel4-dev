"""Standalone I/O, hashing, locking, and event primitives for regen.checker.

Keeping these lightweight utilities inside regen.checker lets the Isabelle
checker runtime be used, tested, and published independently of higher-level
ProofMason planning or orchestration packages. When regen.infrastructure is
installed alongside regen.checker, event emission delegates to it seamlessly.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from uuid import uuid4

SESSION_CATALOGS = (
    "lib/Word_Lib", "lib/ML_Utils", "lib/Basics", "lib/Eisbach_Tools",
    "lib/Monads", "lib/sep_algebra", "lib", "tools/c-parser",
    "tools/autocorres", "tools/asmrefine", "spec", "proof",
)

NODE_MARKER = re.compile(r"(?:^|\n)REGEN_NODE ([^\r\n]+)")

_OBSERVER: ContextVar = ContextVar("checker_event_observer", default=None)
_STDOUT_LOCK = threading.RLock()


def extract_last_node_marker(output: str) -> tuple[str | None, int]:
    """Return the last completed diagnostic marker and the total marker count."""
    markers = NODE_MARKER.findall(output)
    return (markers[-1] if markers else None), len(markers)


def digest(value) -> str:
    """Canonical SHA-256 hex digest of a JSON-serializable object."""
    result = hashlib.sha256()
    encoder = json.JSONEncoder(sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    for chunk in encoder.iterencode(value):
        result.update(chunk.encode("utf-8"))
    return result.hexdigest()


def _same_file_bytes(left: Path, right: str) -> bool:
    with open(left, "rb") as first, open(right, "rb") as second:
        while True:
            chunk = first.read(1024 * 1024)
            if chunk != second.read(1024 * 1024):
                return False
            if not chunk:
                return True


def durable(path: Path, value, *, immutable: bool = False) -> None:
    """Atomically write JSON with fsync on both file and parent directory."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "wb") as stream:
            encoder = json.JSONEncoder(sort_keys=True, ensure_ascii=False, indent=2)
            for chunk in encoder.iterencode(value):
                stream.write(chunk.encode("utf-8"))
            stream.write(b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        if immutable:
            try:
                os.link(name, path)
            except FileExistsError:
                if not _same_file_bytes(path, name):
                    raise ValueError(f"immutable artifact collision: {path}")
        else:
            os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def freeze_evidence(value):
    """Embed checker source/log bytes before their mutable filenames are reused."""
    if isinstance(value, list):
        return [freeze_evidence(v) for v in value]
    if not isinstance(value, dict):
        return value
    result = {key: freeze_evidence(v) for key, v in value.items()}
    for key in ("source", "log"):
        name = value.get(key)
        if key + "_content" in value:
            raw = value[key + "_content"].encode("utf-8")
            if hashlib.sha256(raw).hexdigest() != value.get(key + "_sha256"):
                raise ValueError("embedded checker evidence bytes mismatch")
            continue
        if isinstance(name, str) and Path(name).is_file():
            raw = Path(name).read_bytes()
            result[key + "_content"] = raw.decode("utf-8")
            result[key + "_sha256"] = hashlib.sha256(raw).hexdigest()
    return result


@contextmanager
def observe_checker_events(observer):
    """Install a task-local observer for standalone checker event emission."""
    token = _OBSERVER.set(observer)
    try:
        yield
    finally:
        _OBSERVER.reset(token)


def emit_event(event: str, **fields) -> None:
    """Emit a checker progress event, delegating to regen.infrastructure if present."""
    try:
        from regen.infrastructure.progress_events import emit_event as _infra_emit
    except ImportError:
        _infra_emit = None
    if _infra_emit is not None:
        _infra_emit(event, **fields)
        return
    if event.endswith("_heartbeat"):
        return
    observer = _OBSERVER.get()
    if observer is not None:
        observer(event, fields)
    payload = {"time": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
    try:
        with _STDOUT_LOCK:
            print("[regen-event] " + json.dumps(payload, ensure_ascii=False, default=str), flush=True)
    except (BrokenPipeError, OSError):
        pass


@contextmanager
def generation_exclusion(category: str, **fields):
    """Mark a bounded infrastructure exclusion window."""
    try:
        from regen.infrastructure.progress_events import generation_exclusion as _infra_excl
    except ImportError:
        _infra_excl = None
    if _infra_excl is not None:
        with _infra_excl(category, **fields):
            yield
        return
    phase_id = uuid4().hex
    emit_event("generation_exclusion_started", phase_id=phase_id, category=category, **fields)
    try:
        yield
    finally:
        emit_event("generation_exclusion_finished", phase_id=phase_id, category=category, **fields)


@contextmanager
def copy_lock(parent: Path):
    """Serialize heap copy/repair operations per filesystem device for this user."""
    root = Path("/tmp") / f"regen-heap-copy-{os.getuid()}"
    root.mkdir(mode=0o700, exist_ok=True)
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("heap-copy lock directory must be user-owned and private")
        descriptor = os.open(
            f"device-{parent.stat().st_dev}.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        try:
            info = os.fstat(descriptor)
            if (
                info.st_uid != os.getuid()
                or not stat.S_ISREG(info.st_mode)
                or info.st_mode & 0o077
            ):
                raise PermissionError("heap-copy lock must be a private regular file")
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)
    finally:
        os.close(directory)
