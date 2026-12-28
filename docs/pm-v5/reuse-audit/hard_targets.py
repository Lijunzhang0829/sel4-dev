"""Freeze historical Refine cohorts or score a finished, uninterrupted eight-hour arm."""
import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
from pathlib import Path


BENCHMARK = "0041459ac815ae5a604a79659109c180af18bc62a200326efaf225b8b40184e6"
HISTORY = ("proofmason-refine-v5-w3-c4-8h-20261224-001",
           "proofmason-refine-adaptive-a6-auto-8h-20261225-warm-002")


def load(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def events(root):
    seen = set()
    with (root / "log/timeline.jsonl").open("rb") as stream:
        for line in stream:
            e = json.loads(line)
            if e["event_id"] in seen:
                raise ValueError("Duplicate timeline event")
            seen.add(e["event_id"])
            yield e


def benchmark(root):
    path = root / "task/benchmark.json"
    if sha(path) != BENCHMARK:
        raise ValueError("Wrong Refine contract set")
    return {c["id"]: c["name"] for c in load(path)["contracts"]}


def probe(e):
    return e["event_type"] == "probe_finished" and e["status"] != "service_lost"


def freeze(reports):
    history, counts, tail, attempted, submitted = [], [], set(), set(), set()
    for i, name in enumerate(HISTORY):
        root = reports / name
        names = benchmark(root)
        result = load(root / "log/result.json")
        integrity = load(root / "log/integrity.json")
        current = set(load(root / "log/cutoff/selected.json"))
        if (not integrity["projection_ok"] or integrity["issues"] or not current <= names.keys()
                or len(current) != result["selected_targets"]):
            raise ValueError("History selection mismatch")
        if i == 0:
            if result["status"] != "budget_exhausted" or result["consumed_total_seconds"] != 28800:
                raise ValueError("Expected the original eight-hour cutoff")
            tail = names.keys() - current
        probes, seen = Counter(), set()
        for e in events(root):
            if probe(e) and e.get("logical_target") in names:
                if e["probe_id"] in seen:
                    raise ValueError("Duplicate historical probe")
                seen.add(e["probe_id"])
                probes[e["logical_target"]] += 1
            if i == 0 and e["event_type"] == "job_submitted":
                submitted.update(e["target_ids"])
        if i == 0:
            attempted = tail & probes.keys()
        counts.append(probes)
        history.append(dict(campaign=name, selected=len(current), probes=sum(probes.values()),
                            integrity=result["log_integrity"], unfinished=integrity["unfinished"],
                            timeline_sha256=sha(root / "log/timeline.jsonl"),
                            cutoff_sha256=sha(root / "log/cutoff/selected.json")))
    total = counts[0] + counts[1]
    ordered = sorted(names, key=lambda t: (-total[t], t))
    threshold = total[ordered[(len(names) - 1) // 10]]
    high = {t for t in names if total[t] >= threshold}
    groups = dict(high_probe=sorted(high), deadline_tail=sorted(tail), both=sorted(high & tail),
                  tail_probed=sorted(attempted), tail_submitted=sorted(submitted & tail))
    ranking = [dict(id=t, name=names[t], rank=1 + sum(n > total[t] for n in total.values()),
                    probes=[c[t] for c in counts], total=total[t]) for t in ordered if t in high | tail]
    return dict(benchmark_sha256=BENCHMARK, history=history, groups=groups, probe_threshold=threshold,
                rule="Top decile by pooled historical logical-target probe finishes, excluding service_lost, ties included",
                ranking=ranking)


def signals(root, path, stamps, submits):
    evidence = load(path)
    if evidence["campaign"] != root.name or evidence["targets"] != len(stamps):
        raise ValueError("Wrong collaboration evidence")
    sets = {k: set(v["targets"]) for k, v in evidence["overlap"].items()}
    # A later batch can be accepted after initial publication even if it was already queued.
    sets["library_prior_cross_role"] = {r["target"] for r in evidence["library"]["references"]
        if r["target"] in sets["library"] and stamps[r["first"]] < submits[r["target"]]["utc_ns"]
        and submits[r["first"]]["agent_id"] != submits[r["target"]]["agent_id"]}
    sets["library_direct"] = {r["target"] for r in evidence["library"]["references"]}
    sets["library_same_attempt"] = {r["target"] for r in evidence["library"]["references"] if r["linked_read"]}
    sets["library_indirect_named"] = {r["target"] for r in evidence["indirect_library"]["evidence"]
                                      if r["named_decisions"]}
    sets["messages_direct_import"] = set(evidence["messages"]["target_sets"]["current_import_matching_version"])
    sets["library_direct_or_indirect"] = sets["library_direct"] | sets["library_indirect_named"]
    sets["provider_aux"] = {r["target"] for r in evidence["provider_helpers"]["details"]}
    sets["provider_aux_cross_role"] = {r["target"] for r in evidence["provider_helpers"]["details"]
                                      if r["cross_role"]}
    return sets


def score(root, frozen, evidence=None):
    names = benchmark(root)
    log = root / "log"
    result = load(log / "result.json")
    cutoff = load(log / "cutoff/selected.json")
    if frozen["benchmark_sha256"] != BENCHMARK or result["budget_seconds"] != 28800:
        raise ValueError("Incompatible protocol")
    if result.get("consumed_seconds") or (log / "resume.json").exists():
        raise ValueError("Active-time alignment for a resumed run requires separate review")
    if (result["selected_targets"] != len(cutoff) or not load(log / "integrity.json")["projection_ok"]
            or not cutoff.keys() <= names.keys()):
        raise ValueError("Cutoff mismatch")
    actual = load(log / "environment-manifest.json")
    reference = load(Path(__file__).with_name("preparation.json"))
    if (actual["config"] != reference["config_reference"]
            or actual["image_digest"] != reference["image_reference"]):
        raise ValueError("Configuration differs from full-feature baseline")
    if (result["model"], result["reasoning_effort"], result["agent_threads"], result["native_slots"]) != (
            "gpt-6.3-astra", "medium", 6, 4):
        raise ValueError("Model, agent cap or effective native slots changed")
    start = datetime.fromisoformat(result["started_at"]).timestamp()
    def at(e):
        return e["utc_ns"] / 1e9 - start

    probes, jobs, stamps, versions, submits, changes = Counter(), {}, {}, {}, {}, []
    for e in events(root):
        if probe(e) and e.get("logical_target") in names and 0 <= at(e) <= 28800:
            probes[e["logical_target"]] += 1
        if e["event_type"] == "job_submitted":
            jobs[e["job_id"]] = e
        if e["event_type"] != "selection_committed":
            continue
        seconds = at(e)
        if not 0 <= seconds <= 28800 or (changes and seconds < changes[-1][0]):
            raise ValueError("Selection outside active budget or out of order")
        for t in e["removed"]:
            del stamps[t], versions[t], submits[t]
        for t in e["added"] + e["replaced"]:
            stamps[t], versions[t] = e["utc_ns"], e["versions"][t]
            submits[t] = jobs.get(e["job_id"], e)
        changes.append((seconds, set(stamps)))
    fingerprints = {t: hashlib.sha256(json.dumps(v, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                    for t,v in cutoff.items()}
    if versions != fingerprints:
        raise ValueError("Final selection does not match timeline versions")
    observed = signals(root, evidence, stamps, submits) if evidence else {}
    groups = dict(frozen["groups"], all=sorted(names))
    progress = {}
    for hour in range(1, 9):
        solved = next((selected for seconds, selected in reversed(changes) if seconds <= hour * 3600), set())
        # A full early success is terminal. Do not project interrupted partial runs.
        if hour * 3600 > result["consumed_total_seconds"] and (len(cutoff) != len(names)
                or result["status"] != "full_submission_ready_for_audit"):
            break
        progress[str(hour)] = {key: len(solved.intersection(ts)) for key,ts in groups.items()}
    rows = []
    for r in frozen["ranking"]:
        t = r["id"]
        rows.append(dict(**r, accepted=t in cutoff, arm_probes=probes[t],
                         accepted_seconds=round(stamps[t]/1e9-start, 3) if t in stamps else None,
                         observed=sorted(k for k,v in observed.items() if t in v)))
    summaries = {key: dict(size=len(g), accepted=len(set(g) & cutoff.keys()),
                           missing=sorted(set(g) - cutoff.keys()),
                           signals={k:len(v.intersection(g)) for k,v in observed.items()})
                 for key,g in groups.items()}
    return dict(campaign=root.name, status=result["status"], integrity=result["log_integrity"],
                consumed_seconds=result["consumed_total_seconds"], by_hour=progress, groups=summaries, rows=rows)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="mode", required=True)
    sub.add_parser("freeze").add_argument("reports", type=Path)
    cmd = sub.add_parser("score")
    cmd.add_argument("stage", type=Path)
    cmd.add_argument("--groups", type=Path, default=Path(__file__).with_name("historical_groups.json"))
    cmd.add_argument("--evidence", type=Path, help="Optional measure.py output from the same completed arm")
    args = cli.parse_args()
    if args.mode == "freeze":
        value = freeze(args.reports)
    else:
        if sha(args.groups) != load(Path(__file__).with_name("preparation.json"))["cohorts_sha256"]:
            raise ValueError("Historical groups changed after staging")
        value = score(args.stage, load(args.groups), args.evidence)
    print(json.dumps(value, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
