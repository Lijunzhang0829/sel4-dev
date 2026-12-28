"""Measure generated-helper displacement under a fixed six-result budget."""
import argparse
import json
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
from replay_queries import HERE, archive_key, foundation, prepare_facts

sys.path.insert(0, str(HERE.parent / "reuse-20261226"))
import library
# Import the verified timeline and time-specific candidate pools without
# regenerating the earlier study's CSVs. Original query strings stay in memory.
with patch.object(library, "save_csv", lambda *args: None):
    import library_recall as replay


def policies(db, env, event):
    target, = event["target_ids"]
    text = replay.query_text[event["query_hash"]]
    explicit = replay.terms(text)
    wanted = explicit | replay.terms(replay.spec[target]["statement"])
    pool = [(s, c) for c in replay.pool(event["i"], target) if (s := replay.score(c, wanted))]
    pool.sort(key=lambda z: (-replay.score(z[1], explicit), -z[0], z[1].state != "selected", z[1].p))
    generated = [c for _, c in pool[:6]]
    base = foundation.search(db, env, text, 6) if text.strip() else []
    # Reconstruct the original mixed list, including exact-name promotions.
    exact = [c for c in generated if c.n == text] + [h for h in base if h.get("exact")]
    mixed = exact + [lane[i] for i in range(6) for lane in (generated, base)
                     if i < len(lane) and lane[i] not in exact]
    return dict(original=generated, interleave=mixed[:6], separate=generated + base[:2])


def summarize(hits, relevant):
    out = {}
    for mode, found in hits.items():
        seen = found & relevant
        targets = {t for t, p, n in seen}
        original = {t for t, p, n in hits["original"] & relevant}
        out[mode] = dict(triples=len(seen), targets=len(targets),
                         distinct_names=len({(p, n) for t, p, n in seen}),
                         lost_targets=sorted(original - targets))
    return out


def measure(db, env):
    cohorts = json.loads((HERE.parent / "reuse-audit/historical_groups.json").read_bytes())
    hard = set(cohorts["groups"]["high_probe"])
    if cohorts["benchmark_sha256"] != prepare_facts.sha(replay.D / "task/benchmark.json"):
        raise ValueError("cohort mismatch")
    hits = {mode: set() for mode in ("original", "interleave", "separate")}
    eligible, base_slots = 0, Counter()
    for event in replay.queries:
        target, = event["target_ids"]
        lists = policies(db, env, event)
        base_slots[sum(isinstance(x, dict) for x in lists["separate"])] += 1
        job = replay.submitted[target]
        if job["thread_id"] != event["thread_id"] or event["i"] >= job["i"]:
            continue
        eligible += 1
        for mode, items in lists.items():
            hits[mode].update((target, c.p, c.n) for c in items if isinstance(c, replay.Candidate)
                              and c.state == "selected")
    report = dict(stage=replay.D.name, environment=env, queries=len(replay.queries),
                  same_submitter_before_submission=eligible, separate_base_slots=dict(base_slots))
    for key, source in (("helpers", "recall-pairs.csv"), ("specs", "recall-specs.csv")):
        labels = {(r["target"], r["provider"], r["name"]): int(r["mixed_query"]) for r in replay.rows(source)}
        if hits["original"] & labels.keys() != {k for k, v in labels.items() if v}:
            raise ValueError("generated ranking does not reproduce archived mixed_query")
        report[key] = summarize(hits, labels.keys())
        report[key + "_high_probe"] = summarize(hits, {k for k in labels if k[0] in hard})
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", required=True, type=Path)
    args = parser.parse_args()
    env = archive_key(replay.D)
    with closing(foundation.connect(args.index, env)) as db:
        print(json.dumps(measure(db, env), indent=2, sort_keys=True))
