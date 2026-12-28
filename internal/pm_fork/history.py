"""Offline PM v5 selection projections. All times are cumulative active seconds.

Only observed commits and their bound inputs are projected. The output cannot
resume agents or reproduce in-flight requests, Resident memory or Probe caches.
No code from the observed run is imported or executed.
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re


NS = 10**9
LIMIT = "Historical selection only. No restored processes, pending jobs or agent contexts."


def _seconds(value):
    if re.fullmatch(r"[0-9]+", str(value)):
        return int(value)
    if re.fullmatch(r"[0-9]+:[0-5][0-9]:[0-5][0-9]", str(value)):
        h, m, s = map(int, value.split(":"))
        return h * 3600 + m * 60 + s
    raise ValueError("Use nonnegative integer seconds or HH:MM:SS")


def _stamp(value):
    at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    delta = at - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * NS + delta.microseconds * 1000


def _fingerprint(value):
    # Match the frozen pmtrace.fingerprint serialization, not file byte hashes.
    data = json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


def _read(path):
    return json.loads(path.read_bytes())


def _events(path):
    with path.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                raise ValueError(f"Incomplete event in {path}")
            yield json.loads(line)


class _Clock:
    def __init__(self, status, resume):
        self.duration = status["budget_seconds"] - status["remaining_seconds"]
        current = status["started_at"]
        prior = status.get("consumed_seconds", 0)
        parts = list(status.get("segments") or resume.get("segments") or [])
        if not parts and prior:
            # Old archives only recorded one resume.
            parts.append([status["original_started_at"], 0])
        if not parts or parts[-1] != [current, prior]:
            parts.append([current, prior])
        self.parts = [(_stamp(t), n * NS) for t, n in parts]
        if (self.parts[0][1] != 0 or prior > self.duration or
                any(t >= u or n > m or m - n > u - t + NS
                    for (t, n), (u, m) in zip(self.parts, self.parts[1:]))):
            raise ValueError("Inconsistent active-time segments")

    def elapsed(self, when):
        limit = self.duration * NS
        for t, base in reversed(self.parts):
            if when >= t:
                elapsed = when - t + base
                return elapsed if elapsed <= limit else None
            limit = base
        return None


def _apply(state, event, selected, prior_hash, checks):
    """Replay exactly one recorded transaction, never the final selected.json."""
    run = event["native_run_id"]
    if not re.fullmatch("[0-9a-f]{32}", run) or event["before"] != prior_hash:
        raise ValueError("Invalid run ID or broken selection hash chain")
    versions = event["versions"]
    check_time, checked = checks.get(run, (0, set()))
    if check_time > event["utc_ns"] or not versions.keys() <= checked:
        raise ValueError(f"Missing earlier successful check for {run}")
    inputs = _read(state / "refine/runs" / run / "manifest.json")["inputs"]
    for key in event["removed"]:
        del selected[key]
    for key, version in versions.items():
        if _fingerprint(inputs[key]) != version:
            raise ValueError(f"Changed historical input for {run}/{key}")
        selected[key] = inputs[key]
    if any(dep not in selected for item in selected.values() for dep in item["imports"]):
        raise ValueError("Historical selection has dangling imports")
    if any(inputs.get(dep) != selected[dep] for key in versions for dep in selected[key]["imports"]):
        raise ValueError("Historical import version mismatch")
    if _fingerprint(selected) != event["after"]:
        raise ValueError(f"Invalid selection digest for {run}")


def _usage(path, clock, start, end):
    if not path.exists():
        return None
    seen = set()
    counts = Counter()
    for e in _events(path):
        if e["kind"] != "response_usage":
            continue
        at = clock.elapsed(round(e["timestamp"] * NS))
        key = e.get("response_id") or e["event_id"]
        if at is None or at > end or key in seen:
            continue
        seen.add(key)
        if at > start:
            counts["responses"] += 1
            for name in ("input_tokens", "cached_input_tokens", "output_tokens"):
                value = (e.get("usage") or {}).get(name)
                if value is None:
                    counts["missing_" + name] += 1
                else:
                    counts[name] += value
    return dict(counts)


def _window(root, start, end, include_selection):
    root = Path(root)
    log = root / "log"
    status = _read(log / "status.json")
    resume = log / "resume.json"
    clock = _Clock(status, _read(resume) if resume.exists() else {})
    if not 0 <= start <= end <= clock.duration:
        raise ValueError(f"Window outside recorded active interval 0..{clock.duration}")
    benchmark = root / "task/benchmark.json"
    task_ids = {c["id"] for c in _read(benchmark)["contracts"]}
    state = root / "work/state"
    timeline = state / "timeline.jsonl"
    if not timeline.exists():
        timeline = log / "timeline.jsonl"
    selected, checks, transactions = {}, {}, {}
    digest = initial_digest = _fingerprint({})
    initial = 0
    counters = Counter()
    last_commit = -1
    for event in _events(timeline):
        at = clock.elapsed(event["utc_ns"])
        if at is None or at > end * NS or event.get("scope", "refine") != "refine":
            continue
        kind = event["event_type"]
        if (kind == "native_finished" and event["operation"] in ("check", "check-batch")
                and event.get("campaign_id") == status["run_id"]):
            if event["status"] in ("passed", "partial"):
                ids = event["target_ids"] if event["status"] == "passed" else event["verified"]
                checks[event["native_run_id"]] = (event["utc_ns"], set(ids))
        if kind == "selection_committed":
            tx = event["tx_id"]
            if tx in transactions and transactions[tx] == event["after"]:
                continue
            if (tx in transactions or event["selection_seq"] != len(transactions) + 1
                    or at < last_commit or event.get("campaign_id") != status["run_id"]
                    or not event["versions"].keys() <= task_ids):
                raise ValueError("Selection transaction order or benchmark mismatch")
            _apply(state, event, selected, digest, checks)
            last_commit = at
            transactions[tx] = digest = event["after"]
            if at <= start * NS:
                initial, initial_digest = len(selected), digest
        if at <= start * NS:
            continue
        if kind == "native_finished":
            counters[f"{event['operation']}_{event['status']}"] += 1
        elif kind == "probe_acquired":
            counters["probe_acquired"] += 1
            counters["probe_wait_seconds"] += event["wait_seconds"]
        elif kind in ("selection_committed", "helper_decision", "board_assign", "board_share",
                      "board_need", "job_submitted", "probe_finished", "build_published"):
            counters[kind] += 1
    report = dict(kind="offline_selection", limits=LIMIT, run_id=status["run_id"],
                  benchmark_sha256=hashlib.sha256(benchmark.read_bytes()).hexdigest(),
                  start_seconds=start, end_seconds=end, initial_count=initial,
                  initial_sha256=initial_digest, selected_count=len(selected), net=len(selected)-initial,
                  selection_sha256=digest, selection_seq=len(transactions),
                  selected_ids=sorted(selected), events=dict(counters),
                  recorded_usage=_usage(log / "metrics/events.jsonl", clock, start*NS, end*NS))
    if include_selection:
        report["selected"] = selected
    return report


def project(root, at, *, include_selection=False):
    """Show the selection through the specified active second, inclusive."""
    return _window(root, 0, _seconds(at), include_selection)


def compare(left, right, start, end):
    """Descriptive comparison of (start, end]. No causal equivalence is implied."""
    a, b = [_window(root, _seconds(start), _seconds(end), False) for root in (left, right)]
    same = a["benchmark_sha256"] == b["benchmark_sha256"]
    return dict(left=a, right=b, same_benchmark=same,
                same_start_selection=same and a["initial_sha256"] == b["initial_sha256"],
                net_delta_right_minus_left=b["net"] - a["net"] if same else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    point = commands.add_parser("project")
    point.add_argument("root", type=Path)
    point.add_argument("--at", required=True)
    point.add_argument("--include-selection", action="store_true",
                       help="Emit historical proof text. Keep this output private.")
    pair = commands.add_parser("compare")
    pair.add_argument("left", type=Path)
    pair.add_argument("right", type=Path)
    pair.add_argument("--start", required=True)
    pair.add_argument("--end", required=True)
    args = vars(parser.parse_args())
    fn = project if args.pop("operation") == "project" else compare
    try:
        print(json.dumps(fn(**args), indent=2, ensure_ascii=False))
    except (KeyError, ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
