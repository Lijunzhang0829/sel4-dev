"""Replay the original pre-namespace base-only predictor on reuse-001 and print JSON.

Run with python3 -B docs/pm-v5/prediction/check_demand.py. Predictions see
only the current body and diagnostic. The frozen base_pairs.csv labels use
the full thread/target history, including prefixes, to define novelty.
"""
from collections import Counter
from contextlib import closing
import csv
import json

import base_prediction as base
import legacy_demand as knowledge_demand
from substitution.history import read_probe, require


LIMIT = 4
PURPOSES = ("proof", "helper")


def replay(db, version):
    rows = {}
    for stream in base.streams():
        last = 0
        for pos, (_, event) in enumerate(stream):
            last = max(last, event["monotonic_ns"])
            if event["probe_purpose"] not in PURPOSES or event["status"] not in ("error", "partial"):
                continue
            pid = event["probe_id"]
            body, log = read_probe(base.STAGE, event)
            signal = knowledge_demand.analyze(event, event["status"], body, log)
            hits = knowledge_demand.base_hits(signal, db, version, LIMIT)
            skipped = event["ml_timeout"] or not event["body_started"]
            if skipped:
                require(not signal["actionable"] and not hits, f"Advice on timeout or prefix failure {pid}")
            else:
                original = base.extract(event, body)
                require(signal["line"] == original["line"], f"Body line mismatch {pid}")
                for field, size in (("goal", 2048), ("command", 512), ("error", 256)):
                    require(signal[field] == original[field][:size], f"{field} mismatch {pid}")

            # Keep the same adjacency and overlap exclusions as base_prediction.
            following = None
            if pos + 1 < len(stream) and last == event["monotonic_ns"]:
                start, nxt = stream[pos + 1]
                if start > last and nxt["probe_purpose"] in PURPOSES:
                    following = nxt["probe_id"]
            rows[pid] = dict(target=event["logical_target"], following=following,
                             kind=signal["kind"], actionable=signal["actionable"], checked=not skipped,
                             hints=[h["canonical"] for h in hits], fresh=set())
    return rows


def summarize(rows):
    pairs = [r for r in rows if r["following"]]
    matches = [set(r["hints"]) & r["fresh"] for r in pairs]
    return dict(probes=len(rows), kinds=Counter(r["kind"] for r in rows),
                diagnostics_checked=sum(r["checked"] for r in rows),
                actionable=sum(r["actionable"] for r in rows),
                with_hints=sum(bool(r["hints"]) for r in rows),
                hints=sum(len(r["hints"]) for r in rows),
                pairs=len(pairs), pairs_with_hints=sum(bool(r["hints"]) for r in pairs),
                positive_pairs=sum(bool(r["fresh"]) for r in pairs),
                fresh_bindings=sum(len(r["fresh"]) for r in pairs),
                hit_pairs=sum(map(bool, matches)), hit_bindings=sum(map(len, matches)),
                hit_targets=len({r["target"] for r, hit in zip(pairs, matches) if hit}))


def main():
    summary = json.loads((base.HERE / "base_summary.json").read_bytes())
    history = json.loads((base.HERE.parent / "reuse-audit/historical_groups.json").read_bytes())
    version = base.archive_key(base.STAGE)
    root = base.ROOT / "reports/pm-foundation" / version
    require(base.prepare_facts.verified(root, version) == summary["index"], "Foundation index mismatch")
    require(base.prepare_facts.sha(base.STAGE / "log/timeline.jsonl") == summary["timeline_sha256"],
            "Timeline mismatch")
    require(base.prepare_facts.sha(base.STAGE / "task/benchmark.json") ==
            history["benchmark_sha256"] == summary["benchmark_sha256"], "Benchmark mismatch")
    with closing(base.foundation.connect(root / "base.sqlite", version)) as db:
        rows = replay(db, version)

    # Read future references only after freezing all rankings.
    with (base.HERE / "base_pairs.csv").open() as labels:
        for label in csv.DictReader(labels):
            if label["label"] == "reference":
                row = rows[label["probe"]]
                require(row["following"] == label["next_probe"] and row["target"] == label["target_id"]
                        and not row["fresh"], "Inconsistent or duplicate reference pair")
                row["fresh"] = set(label["fresh"].split("|"))
    groups = history["groups"]
    results = {"all": summarize(rows.values())}
    for name, targets in (("high_probe", groups["high_probe"]), ("core", groups["both"])):
        results[name] = summarize([r for r in rows.values() if r["target"] in targets])
    for name, counts in summary["coverage"].items():
        require(results[name]["probes"] == sum(counts.values()) and
                results[name]["pairs"] == counts["reference"] + counts["reference_no_new"] and
                results[name]["positive_pairs"] == counts["reference"] and
                results[name]["fresh_bindings"] == summary["reference"][name]["new_bindings"],
                f"Coverage mismatch for {name}")
    print(json.dumps(dict(stage=base.STAGE.name, limit=LIMIT,
                          scope="Production base-only hints from the current body and diagnostic",
                          pairs="Adjacent non-overlapping probes on the same thread and target, both proof/helper",
                          label="New explicit Arch fact citations in the next body, relative to thread/target history",
                          groups=results), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
