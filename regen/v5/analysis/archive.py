"""Read immutable campaign evidence. Never import code from a campaign."""
from collections import Counter
from datetime import datetime
import hashlib
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_bytes())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def checked(log, index, name):
    path = log / name
    if path.resolve() != path or sha(path.read_bytes()) != index.get(name):
        raise ValueError(f"Unbound or changed evidence: {name}")
    return path


def unique(events, run):
    seen = {}
    commits = {}
    result = []
    for event in events:
        if event["campaign_id"] != run:
            raise ValueError("Foreign campaign in timeline")
        key = event["event_id"]
        if key in seen:
            if seen[key] != event:
                raise ValueError("Conflicting event ID")
            continue
        seen[key] = event
        if event.get("event_type") == "selection_committed" and event.get("tx_id"):
            tx = event["tx_id"]
            fields = ("selection_seq", "native_run_id", "before", "after", "added", "replaced", "removed",
                      "versions", "direct_dependencies", "previously_published")
            action = {k:event.get(k) for k in fields}
            if tx in commits:
                if commits[tx] != action:
                    raise ValueError("Conflicting selection transaction")
                continue
            commits[tx] = action
        result.append(event)
    return result


class Clock:
    """Use charged segments. Never subtract two monotonic clocks."""
    def __init__(self, status):
        self.limit = status.get("generation_seconds", status["budget_seconds"] - status["remaining_seconds"])
        start = [status["started_at"], status.get("consumed_seconds", 0)]
        parts = list(status.get("segments") or [])
        if not parts and start[1] and status.get("original_started_at"):
            parts.append([status["original_started_at"], 0])
        if not parts or parts[-1] != start:
            parts.append(start)
        self.parts = [(datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp(), active)
                      for t, active in parts]
        if self.parts[0][1] or start[1] > self.limit:
            raise ValueError("Incomplete campaign clock")
        if any(t >= u or a > b or b-a > u-t+1 for (t, a), (u, b) in zip(self.parts, self.parts[1:])):
            raise ValueError("Inconsistent campaign segments")

    def __call__(self, e):
        ts = e["utc_ns"]/1e9
        limit = self.limit
        for origin, base in reversed(self.parts):
            if ts >= origin:
                value = ts-origin+base
                return round(value, 3) if value <= limit else None
            limit = base
        return None


def load(root, groups=None, *, parent=False):
    root = Path(root).resolve()
    log = root / ("parent-log" if parent else "log")
    index = read(log/"archive.json")
    result = read(checked(log, index, "result.json"))
    run = result["run_id"]
    selected = read(checked(log, index, "cutoff/selected.json"))
    timeline = checked(log, index, "timeline.jsonl")
    integrity = read(checked(log, index, "integrity.json"))
    if not integrity["projection_ok"] or integrity["issues"]:
        raise ValueError("Archive failed its integrity audit")
    manifest = read(checked(log, index, "environment-manifest.json"))
    spec = root/"task/benchmark.json"
    benchmark = sha(spec.read_bytes())
    if benchmark != manifest["files"]["/task/benchmark.json"]:
        raise ValueError("Changed benchmark")
    contracts = {c["id"]: c for c in read(spec)["contracts"]}
    if len(selected) != result["selected_targets"] or not selected.keys() <= contracts.keys():
        raise ValueError("Invalid selection size or contract IDs")
    events = list(map(json.loads, timeline.read_bytes().splitlines()))
    if Counter(e["event_type"] for e in events) != integrity["counts"]:
        raise ValueError("Event count mismatch")
    groups_data = {}
    if groups:
        labels = read(Path(groups))
        if labels["benchmark_sha256"] != benchmark:
            raise ValueError("Historical groups belong to another benchmark")
        groups_data = {k:set(g) for k, g in labels["groups"].items()}
        if any(not g <= contracts.keys() for g in groups_data.values()):
            raise ValueError("Unknown historical group target")
    board_path = root/"work/state/refine/board.json"
    return dict(events=unique(events, run), selected=selected, contracts=contracts,
                owners=read(board_path)["owners"] if board_path.is_file() else {},
                work=root/"work", groups=groups_data, clock=Clock(result),
                provenance=dict(run=run, benchmark=benchmark, timeline=index["timeline.jsonl"],
                                unknown_tail=integrity.get("unknown_tail", True),
                                observed_usage=result.get("usage", {}).get("known_usage")))
