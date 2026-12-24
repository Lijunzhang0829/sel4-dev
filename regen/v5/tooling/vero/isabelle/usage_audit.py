"""Receipt coverage and invocation boundaries. Never count CLI totals as responses."""
from collections import Counter, defaultdict
import json
from pathlib import Path

from .telemetry import TOKEN_FIELDS, normalize_usage

FIELDS = (*TOKEN_FIELDS, "total_tokens", "uncached_input_tokens")


def summarize(records):
    totals, missing = Counter(), Counter()
    first = last = None
    count = invalid = 0
    for row in records:
        count += 1
        when = row["timestamp"]
        first = when if first is None else min(first, when)
        last = when if last is None else max(last, when)
        u = row.get("usage") or {}
        inp, cached = u.get("input_tokens"), u.get("cached_input_tokens")
        out, reasoning = u.get("output_tokens"), u.get("reasoning_output_tokens")
        invalid += int((None not in (inp, cached) and cached > inp)
                       or (None not in (out, reasoning) and reasoning > out))
        uncached = inp-cached if None not in (inp, cached) and cached <= inp else None
        for key in FIELDS:
            value = uncached if key == "uncached_input_tokens" else u.get(key)
            if value is None:
                missing[key] += 1
            else:
                totals[key] += value
    return dict(responses=count, first_response_at=first, last_response_at=last,
                known_usage={k: totals.get(k) for k in FIELDS},
                missing_fields=dict(missing), invalid_subsets=invalid,
                cache_split_complete=bool(count and not invalid and not missing["uncached_input_tokens"]))


def groups(records, key):
    result = defaultdict(list)
    for row in records:
        result[row.get(key) or "unknown"].append(row)
    return {k: summarize(v) for k, v in sorted(result.items())}


def agent_labels(events, run_id):
    """Report observed workspace identities. Ambiguous names never merge receipts."""
    labels = defaultdict(set)
    for event in events:
        thread, name = event.get("thread_id"), event.get("agent_id")
        if (event.get("campaign_id")==run_id and isinstance(thread, str) and thread
                and isinstance(name, str) and name):
            labels[thread].add(name)
    return {t:sorted(names) for t,names in labels.items()}


def breakdown(rows, *, session_diff=None, projection_ok=None, recovery=()):
    """Account for each response once, keeping attribution separate from observation."""
    starts, ends, stops, requests, receipts = {}, {}, {}, {}, {}
    reasons, bound = defaultdict(set), defaultdict(dict)
    issues = set()
    for row in rows:
        kind, ident = row["kind"], row.get("invocation_id") or "unknown"
        if kind == "response_usage":
            rid = row["response_id"]
            if rid in receipts:
                raise ValueError("duplicate response identity")
            receipts[rid] = row
        elif kind == "invocation_started":
            starts[ident] = row
        elif kind == "invocation_finished":
            ends[ident] = row
        elif kind == "invocation_stopped":
            stops[ident] = row
        elif kind == "invocation_stop_requested":
            requests[ident] = row
        elif kind == "usage_missing":
            reasons[ident].add(row["reason"])
        elif kind == "invocation_thread":
            bound[ident][row["thread_id"]] = row.get("role")
    for r in recovery:
        if not r["usage_complete"] and not reasons[r["invocation_id"]]:
            reasons[r["invocation_id"]].add("reconciliation_incomplete")
    buckets = defaultdict(list)
    ordered = sorted(starts, key=lambda i: starts[i]["timestamp"])
    for row in receipts.values():
        ident = row.get("invocation_id") or "unknown"
        buckets[ident].append(row)
        when = row["timestamp"]
        expected = next((i for i in reversed(ordered) if starts[i]["timestamp"] <= when), None)
        if expected != ident or (ident in ends and when > ends[ident]["timestamp"]):
            reasons[ident].add("outside_invocation_window")
        if row.get("thread_id") not in bound[ident]:
            reasons[ident].add("thread_not_bound")
    result = {}
    for i in sorted(set(starts)|set(ends)|set(buckets)|set(reasons)|set(requests)|set(stops)):
        start, end = starts.get(i, {}), ends.get(i, {})
        at, until = start.get("timestamp"), end.get("timestamp")
        summary = summarize(buckets[i])
        if at is None:
            reasons[i].add("start_unobserved")
        if until is None:
            reasons[i].add("end_unobserved")
        elif end.get("status") != "completed" or end.get("returncode", 0) != 0:
            reasons[i].add("interrupted")
        if (end.get("accounting") or {}).get("unreported_usage_possible"):
            reasons[i].add("collector_incomplete")
        if None not in (at,until) and until < at:
            reasons[i].add("negative_elapsed")
        if not buckets[i]:
            reasons[i].add("no_responses")
        if summary["missing_fields"].get("total_tokens"):
            reasons[i].add("partial_response")
        if summary["invalid_subsets"]:
            reasons[i].add("invalid_token_subsets")
        result[i] = dict(**summary, started_at=at, finished_at=until,
            status=end.get("status","unclosed"), returncode=end.get("returncode"),
            stop_cause=requests.get(i, stops.get(i, {})).get("cause"),
            stop_requested_at=requests.get(i, {}).get("timestamp"),
            elapsed_seconds=until-at if None not in (at,until) else None,
            by_thread=groups(buckets[i],"thread_id"), bound_roles=bound[i],
            issues=sorted(reasons[i]))
        issues.update(reasons[i])
    if not receipts:
        issues.add("no_responses")
    if projection_ok is not True:
        issues.add("projection_mismatch" if projection_ok is False else "projection_unchecked")
    if session_diff is None:
        issues.add("session_unchecked")
    elif any(session_diff.values()):
        issues.add("session_mismatch")
    return dict(schema_version=1, **summarize(receipts.values()), invocations=result,
                by_thread=groups(receipts.values(),"thread_id"), issues=sorted(issues),
                session_diff=session_diff, projection_ok=projection_ok,
                usage_complete=not issues, unreported_usage_possible=bool(issues))


def compare_sessions(responses, raw, broken):
    return dict(only_session=len(raw.keys()-responses.keys()), only_ledger=len(responses.keys()-raw.keys()),
                mismatches=sum(responses[k]["usage"]!=raw[k] for k in responses.keys() & raw.keys()),
                invalid_session_records=broken)


def offline(folder, snapshot=None):
    """Read immutable ledger files. Never reopen a campaign for writing."""
    from .campaign_log import lines
    folder = Path(folder)
    metrics = folder/"metrics"
    try:
        manifest = json.loads((metrics/"manifest.json").read_bytes())
    except PermissionError:
        manifest = json.loads((folder/"start.json").read_bytes())
    projection = list(lines(metrics/"events.jsonl"))
    torn = sum(bool(r.get("torn")) for r in projection)
    try:
        rows = [json.loads(p.read_bytes()) for p in (metrics/"events").glob("*.json")]
        source_kind = "ledger"
    except PermissionError:
        rows = [r for r in projection if not r.get("torn")]
        source_kind = "projection"
    if not rows or any(r["run_id"] != manifest["run_id"] for r in rows):
        raise ValueError("missing or foreign ledger")
    index = {r.get("event_id"):r for r in projection}
    ok = len(rows)==len(projection)==len(index) and all(index.get(r["event_id"])==r for r in rows)
    if source_kind == "projection":
        ok = False if torn else None
    raw, broken, source = {}, 0, None
    if snapshot:
        import tarfile
        source = "snapshot_sessions"
        with tarfile.open(snapshot, "r|*") as archive:
            for member in archive:
                if not member.isfile() or not member.name.startswith(("sessions/","archived_sessions/")) or not member.name.endswith(".jsonl"):
                    continue
                for line in archive.extractfile(member):
                    try:
                        event = json.loads(line)
                        if event.get("type") != "token_usage_record":
                            continue
                        payload = event["payload"]
                        rid = payload["response_id"]
                        usage = normalize_usage(payload.get("usage"))
                        if not rid or raw.setdefault(rid,usage)!=usage:
                            broken += 1
                    except (ValueError, AttributeError, TypeError, KeyError):
                        broken += 1
    elif (folder/"session-usage.json").exists():
        source = "exported_session_usage"
        raw = json.loads((folder/"session-usage.json").read_bytes())
        if (folder/"reconciliation.json").exists():
            broken = json.loads((folder/"reconciliation.json").read_bytes())["session_diff"]["invalid_session_records"]
    receipts = {r["response_id"]:r for r in rows if r["kind"]=="response_usage"}
    diff = compare_sessions(receipts,raw,broken) if source else None
    timeline = folder/"timeline.jsonl"
    if not timeline.exists():
        timeline = folder.parent/"work/state/timeline.jsonl"
    return dict(campaign_id=manifest["run_id"], session_source=source, ledger_source=source_kind,
                observed_agents=agent_labels(lines(timeline),manifest["run_id"]),
                **breakdown(rows,session_diff=diff,projection_ok=ok))


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=offline.__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--snapshot", type=Path)
    args = parser.parse_args()
    print(json.dumps(offline(args.log,args.snapshot),sort_keys=True,indent=2))
