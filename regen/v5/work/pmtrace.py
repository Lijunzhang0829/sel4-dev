"""Process-safe, metadata-only event stream for the shared CLI."""
import fcntl
import hashlib
import itertools
import json
import os
from pathlib import Path
import time
import uuid

ROOT = Path(__file__).resolve().parent
PROCESS = uuid.uuid4().hex
SEQ = itertools.count(1)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def identity():
    return dict(campaign_id=os.getenv("CAMPAIGN_ID", "local"),
                invocation_id=os.getenv("PM_INVOCATION"),
                thread_id=os.getenv("CODEX_THREAD_ID"),
                agent_id=os.getenv("PM_AGENT"),
                job_id=os.getenv("PM_JOB"),
                execution_id=os.getenv("PM_EXECUTION"),
                native_run_id=os.getenv("PM_NATIVE_RUN"),
                attempt_id=os.getenv("PM_ATTEMPT"))


def owners(home, targets):
    path = home / "board.json"
    if not path.is_file():
        return {}
    mapping = json.loads(path.read_bytes()).get("owners", {})
    return {k:mapping.get(k) for k in targets}


def emit(kind, /, **fields):
    path = ROOT / "state/timeline.jsonl"
    path.parent.mkdir(exist_ok=True)
    row = {**identity(), **fields, "event_type": kind, "schema_version": 2,
           "producer": PROCESS, "producer_seq": next(SEQ), "event_id": uuid.uuid4().hex,
           "pid": os.getpid(), "monotonic_ns": time.monotonic_ns(), "utc_ns": time.time_ns()}
    with path.open("a+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0, 2)
        if stream.tell():
            stream.seek(-1, 2)
            if stream.read(1) != b"\n":
                stream.write(b"\n")  # retain torn record as evidence
        stream.write((json.dumps(row, separators=(",", ":"))+"\n").encode())
        stream.flush()
        if kind.startswith(("selection_", "job_", "build_")):
            os.fsync(stream.fileno())
    return row["event_id"]
