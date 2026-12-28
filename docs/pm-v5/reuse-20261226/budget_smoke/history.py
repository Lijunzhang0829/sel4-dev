"""Describe already-recorded helper probes in reuse-001. No replay or model calls.

Run python3 docs/pm-v5/reuse-20261226/budget_smoke/history.py from any directory.
All fraction fields use 0..1 and are null for an empty denominator.
"""
import hashlib
import json
import math
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN_ID = "proofmason-refine-reuse-a6-auto-8h-20261226-001"
RUN = HERE.parents[3] / "reports" / RUN_ID
BUDGETS = (1, 2, 5, 10)


def ratio(n, d):
    return round(n / d, 6) if d else None


def distribution(samples):
    """Nearest-rank empirical percentiles in seconds."""
    xs = sorted(samples)
    if not xs:
        return {"n": 0}
    return {"n": len(xs), **{f"p{q}": round(xs[math.ceil(len(xs)*q/100)-1], 5)
                             for q in (25, 50, 75, 90, 95, 99, 100)}}


def classify(e):
    if e["status"] == "timeout":
        return "client_timeout"
    stage = "body" if e["body_started"] else "before_body"
    if e["ml_timeout"]:
        return "ml_timeout_" + stage
    if e["status"] == "error":
        return "error_" + stage
    return e["status"]


def load():
    config = json.loads((RUN / "log/result.json").read_bytes())
    assert config["run_id"] == RUN_ID and not config["recovery_charged_seconds"]
    first, last = [datetime.fromisoformat(config[k]).timestamp()
                   for k in ("started_at", "finished_at")]
    records = defaultdict(dict)
    checksum = hashlib.sha256()
    with (RUN / "work/state/timeline.jsonl").open("rb") as f:
        for line in f:
            checksum.update(line)
            e = json.loads(line)
            if e.get("probe_purpose") != "helper" or not e["event_type"].startswith("probe_"):
                continue
            assert e["campaign_id"] == RUN_ID and first <= e["utc_ns"]/1e9 <= last
            phase = e["event_type"]
            assert phase not in records[e["probe_id"]]
            records[e["probe_id"]][phase] = e
    rows = []
    for phases in records.values():
        queued, acquired, e = [phases[k] for k in ("probe_queued", "probe_acquired", "probe_finished")]
        assert queued["request_hash"] == acquired["request_hash"] == e["request_hash"]
        probed = e["seconds"]
        wait = acquired["wait_seconds"]
        assert probed >= 0 and wait >= 0
        assert e["body_started"] == (e["prefix_seconds"] is not None)
        assert not (e["long_requested"] and e["warm_prefix"])
        mode = "long" if e["long_requested"] else "warm_prefix" if e["warm_prefix"] else "short"
        rows.append(dict(mode=mode, state=classify(e), target=e.get("logical_target"),
                         raw=queued["raw"], key=e["request_hash"], acquired_s=probed,
                         wait_s=wait, queued_plus_service_s=wait + probed,
                         prefix_s=e["prefix_seconds"],
                         started_ns=queued["monotonic_ns"], finished_ns=e["monotonic_ns"]))
    return sorted(rows, key=lambda r: r["started_ns"]), checksum.hexdigest()


def targets(rows):
    return {e["target"] for e in rows if e["target"]}


def summarize(rows, clock="acquired_s"):
    success = [r for r in rows if r["state"] == "finished"]
    feedback = [r for r in rows if r["state"] in
                ("finished", "partial", "error_before_body", "error_body")]
    counts = {}
    for budget in BUDGETS:
        fast = [r for r in success if r[clock] <= budget]
        replies = sum(r[clock] <= budget for r in feedback)
        counts[budget] = {
            "non_timeout_feedback": replies,
            "feedback_fraction_all": ratio(replies, len(rows)),
            "finished": len(fast),
            "finished_fraction_all": ratio(len(fast), len(rows)),
            "finished_fraction_of_observed_finished": ratio(len(fast), len(success)),
            "observed_finished_later": len(success) - len(fast),
            "observed_finished_later_fraction": ratio(len(success)-len(fast), len(success)),
            "targets_all_observed_finishes_later": len(targets(success)-targets(fast)),
        }
    return dict(requests=len(rows), observed_finished=len(success),
                targets_with_finish=len(targets(success)), status=dict(Counter(r["state"] for r in rows)),
                seconds=distribution(r[clock] for r in rows),
                finished_seconds=distribution(r[clock] for r in success),
                by_budget_s=counts)


def retries(rows):
    by_key = defaultdict(list)
    for r in rows:
        by_key[r["key"]].append(r)
    timed_out = retried = later_finished = 0
    for requests in by_key.values():
        first = next((r for r in requests if r["state"].startswith("ml_timeout")), None)
        if first:
            timed_out += 1
            later = [r for r in requests if r["started_ns"] >= first["finished_ns"]]
            retried += bool(later)
            later_finished += any(r["state"] == "finished" for r in later)
    return dict(unique_request_hashes=len(by_key), hashes_with_ml_timeout=timed_out,
                hashes_retried_after_first_timeout=retried,
                hashes_later_finished_after_first_timeout=later_finished)


def main():
    rows, checksum = load()
    firsts = {}
    for r in rows:
        firsts.setdefault(r["key"], r)
    data = dict(
        run=RUN_ID, timeline_sha256=checksum,
        population="All archived probe_finished events labelled helper; one row per probe_id. Includes retries.",
        interpretation=[
            "Descriptive cutoffs on observed latencies. No changed timeout was executed. Not a causal prediction, proof success rate, or savings estimate.",
            "finished means PROBE_FINISHED for a disposable fragment, not formal acceptance. partial is an open proof. Non-timeout feedback includes finished, partial and ordinary errors.",
            "acquired_s is client seconds after acquiring the lane including prefix, dispatch, computation and polling. wait_s measures lane lock queueing. Neither includes the agent or full process launch.",
            "The default clock excludes queueing. The service-plus-queue sensitivity adds wait_s. A budget cutoff on either clock differs from ML execution time.",
            "A late finish is an actually finished fragment whose recorded latency exceeds the cutoff. Target counts include only nonempty logical_target values; different helpers may share one target.",
            "ml_timeout is the ML timeout diagnostic, recorded as error. before_body means no PROBE_BODY marker. A body timeout may reflect the total budget or the command segment. status=timeout instead means missing PROBE_DONE at the 240 s client limit.",
            "ML total soft limits are 10, 40, 140 s for short, warm_prefix, long. Each segment is capped at 32 s, warm_prefix body at 10 s. Soft limits can be exceeded.",
            "Each distinct request_hash identifies context, full prefix and body, not lane, timeout, target, actor or cache state. Identical retries can see warmer caches. Different modes select different workloads.",
            "No attempt was made to infer which reuse action caused a probe outcome. Quantiles use nearest rank and times are in seconds.",
        ],
        source="Archived work/probe:79-120,142-194 and work/probe.ML:143-177",
        raw=sum(r["raw"] for r in rows), logical_targets=len(targets(rows)),
        no_target=sum(not r["target"] for r in rows),
        all=summarize(rows),
        by_mode={mode:summarize([r for r in rows if r["mode"] == mode])
                 for mode in ("short","warm_prefix","long")},
        including_wait=summarize(rows, "queued_plus_service_s"),
        first_by_request_hash=summarize(list(firsts.values())),
        wait_s=distribution(r["wait_s"] for r in rows),
        prefix_s_when_body_started=distribution(r["prefix_s"] for r in rows if r["prefix_s"] is not None),
        retry_observations=retries(rows))
    HERE.joinpath("history.json").write_text(json.dumps(data, indent=2)+"\n")


if __name__ == "__main__":
    main()
