"""Causal projections of an archived query stream. No model or proof calls.

Use the original query recovery only in memory. Hold all non-retrieval events
fixed across arms. Scoring labels are joined *after* computing the rankings.
"""
import argparse
from collections import defaultdict
import csv
import hashlib
import json
from pathlib import Path
import sys
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))
from regen.v5.work.retirement import History, Window, POLICIES, KINDS
sys.path.insert(0, str(HERE.parent / "reuse-20261226"))
import library
with patch.object(library, "save_csv", lambda *args: None):
    import library_recall as archive

# Diagnostic sensitivity, no search for a best policy or target-specific tuning.
ARMS = {k:(k,8,8) for k in POLICIES}
ARMS.update({f"K4-b{b}-f{f}":("K4",b,f) for b in (4,8,16)
             for f in (4,8,16,10**9) if (b,f)!=(8,8)})


def write_table(path, rows):
    with path.open("w", newline="", encoding="utf-8") as fd:
        table = csv.DictWriter(fd, list(rows[0]), lineterminator="\n")
        table.writeheader()
        table.writerows(rows)


def replay():
    histories = {(b,f):History(len(archive.spec),b,f) for _,b,f in ARMS.values()}
    queries = {e["i"]:e for e in archive.queries}
    rows, rankings, snapshots = [], defaultdict(dict), {}
    cutoffs = iter((50,75,90,95))
    cutoff = next(cutoffs)
    main = histories[8,8]
    with (archive.D / "log/timeline.jsonl").open() as stream:
        for idx, line in enumerate(stream):
            event = json.loads(line)
            if event["event_type"] in KINDS:
                for h in histories.values():
                    h.observe(event)
                if main.problem:
                    raise ValueError(main.problem)
                if cutoff and 100 * main.count >= cutoff * len(archive.spec):
                    keys = {(c.p,c.n) for c in archive.pool(idx+1, None)
                            if c.kind != "spec" and c.state == "selected"}
                    snapshots[cutoff] = (idx, main.count, {})
                    for policy in POLICIES:
                        window = Window(main, policy, None)
                        snapshots[cutoff][2][policy] = {k for k in keys if window.active(k)}
                    cutoff = next(cutoffs, None)
            if idx not in queries:
                continue
            e = queries[idx]
            assert event["event_id"] == e["event_id"]
            assert main.accepted == {t for t in archive.spec if archive.pub[t]<idx}
            target, = e["target_ids"]
            explicit = archive.terms(archive.query_text[e["query_hash"]])
            wanted = explicit | archive.terms(archive.spec[target]["statement"])
            scored = [(c,archive.score(c,wanted),archive.score(c,explicit))
                      for c in archive.pool(idx,target)]
            # Only selected auxiliary declarations can leave the candidate set.
            assert all(c.p in main.published for c,_,_ in scored if c.state=="selected")
            scored.sort(key=lambda z:(-z[2], -z[1], z[0].state!="selected", z[0].p))
            for label, (mode, bands, failures) in ARMS.items():
                window = Window(histories[bands,failures], mode, target)
                top, revived = [], 0
                for c,score,qs in scored:
                    helper = c.state=="selected" and c.kind!="spec"
                    before = window.stats["reactivated"]
                    if helper and not window.admit((c.p,c.n), score, qs):
                        continue
                    if score and len(top)<6:
                        top.append(c)
                        revived += window.stats["reactivated"] > before
                rankings[label][idx] = [(c.p,c.n,c.state) for c in top]
                rows.append(dict(event_id=e["event_id"], target=target, arm=label, **window.stats,
                                 returned=len(top), revived_top6=revived,
                                 helper_top6=sum(c.state=="selected" and c.kind!="spec" for c in top)))
    assert len(rankings["K0"]) == 355 and main.count == len(archive.spec)
    return rows, rankings, snapshots


def labels(file):
    rows = archive.rows(file)
    return {(r["target"],r["provider"],r["name"]):r for r in rows}


def checkpoints(snapshots, helpers, high):
    submitted = {t:e["i"] for t,e in archive.submitted.items()}
    stats = []
    for percent,(idx,accepted,pools) in snapshots.items():
        future = {(t,p,n) for t,p,n in helpers if submitted[t]>idx and (p,n) in pools["K0"]}
        for arm, keys in pools.items():
            remaining = {(t,p,n) for t,p,n in future if (p,n) in keys}
            stats.append(dict(percent=percent,accepted=accepted,arm=arm,active=len(keys),
                              eligible=len(pools["K0"]),future_names=len({(p,n) for t,p,n in future}),
                              active_future_names=len({(p,n) for t,p,n in remaining}),
                              future_hard_pairs=sum(t in high for t,p,n in future),
                              inactive_future_hard_pairs=sum(t in high for t,p,n in future-remaining)))
    return stats


def evaluate(rows, rankings, snapshots):
    cohort = json.loads((HERE.parent/"reuse-audit/historical_groups.json").read_bytes())
    assert cohort["benchmark_sha256"] == hashlib.sha256((archive.D/"task/benchmark.json").read_bytes()).hexdigest()
    high = set(cohort["groups"]["high_probe"])
    helpers, specs = labels("recall-pairs.csv"), labels("recall-specs.csv")
    relevant = {key for key, row in helpers.items() if int(row["calls"])}
    valid = {e["i"]:e["target_ids"][0] for e in archive.queries
             if (job:=archive.submitted[e["target_ids"][0]])["i"]>e["i"]
             and job["thread_id"]==e["thread_id"]}
    end75, end90 = snapshots[75][0], snapshots[90][0]
    quiet = set(snapshots[75][2]["K0"]) - {
        (p,n) for t,p,n in helpers if end75<archive.submitted[t]["i"]<=end90}
    late = {(t,p,n) for t,p,n in helpers if (p,n) in quiet and archive.submitted[t]["i"]>end90}
    assert len(quiet)==476 and len(late)==65 and len({(p,n) for _,p,n in late})==57
    summary = dict(run=archive.D.name, benchmark_sha256=cohort["benchmark_sha256"],
                   queries=len(archive.queries), eligible_queries=len(valid),
                   targets_queried=len(set(valid.values())), high_probe_targets_queried=len(set(valid.values()) & high),
                   reference=dict(helpers_with_query=len(relevant),
                                  hard_helpers_with_query=sum(t in high for t,p,n in relevant)),
                   arms={})
    base = None
    changes = []
    for arm, lists in rankings.items():
        seen = {(valid[i],p,n) for i in valid for p,n,state in lists[i] if state=="selected"}
        reached = seen & helpers.keys()
        if arm=="K0":
            base = reached
            for table in (helpers,specs):
                assert seen & table.keys()=={key for key,r in table.items() if int(r["mixed_query"])}
        assert reached <= relevant
        data = [r for r in rows if r["arm"]==arm]
        counters = {f:sum(r[f] for r in data) for f in
                    ("eligible","active","dormant","reactivated","revived_top6","returned","helper_top6",
                     "pressure","matching","suppressed_matches")}
        inactive = counters["dormant"] - counters["reactivated"]
        hard = {t for t,p,n in reached if t in high}
        dropped = base-reached
        group = {t for t,p,n in base}
        changed = sum(v!=rankings["K0"][i] for i,v in lists.items())
        used = {x[1:] for x in late}
        pools = snapshots[90][2]
        result = dict(counters,
                      inactive_pct=round(100*inactive/counters["eligible"],2),
                      suppressed_matching_pct=round(100*counters["suppressed_matches"]/counters["matching"],2),
                      queries_changed=changed,
                      affected_hard_queries=sum(lists[i]!=rankings["K0"][i] and t in high for i,t in valid.items()),
                      helpers=len(reached), targets=len({t for t,p,n in reached}),
                      hard_helpers=sum(t in high for t,p,n in reached), hard_targets=len(hard),
                      specs=len(seen & specs.keys()), lost=len(dropped), gained=len(reached-base),
                      hard_lost=sum(t in high for t,p,n in dropped),
                      lost_targets=sorted(group-{t for t,p,n in reached}),
                      late_pairs_with_eligible_query=len(late & relevant),
                      late_pairs_recalled=len(late & reached),
                      late_pairs_recalled_after90=len(late & {(valid[i],p,n) for i in valid if i>end90
                                         for p,n,state in lists[i] if state=="selected"}))
        if arm in POLICIES:
            result["late57_dormant_at_90"]=len(used-pools[arm])
            for key in sorted(dropped | (reached-base)):
                changes.append(dict(arm=arm,change="lost" if key in dropped else "gained",
                                    target=key[0],provider=key[1],name=key[2],high_probe=key[0] in high))
        summary["arms"][arm] = result
    return summary, changes, checkpoints(snapshots, helpers, high)


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--out",type=Path, default=HERE)
    out=cli.parse_args().out
    out.mkdir(exist_ok=True,parents=True)
    rows,rankings,snapshots=replay()
    summary, changes, points=evaluate(rows,rankings,snapshots)
    write_table(out/"query-windows.csv", [r for r in rows if r["arm"] in POLICIES])
    write_table(out/"checkpoints.csv", points)
    write_table(out/"changed-references.csv", changes)
    (out/"replay.json").write_text(json.dumps(summary,indent=2)+"\n")
    print(json.dumps({k:v for k,v in summary.items() if k!="arms"}))
    for name,r in summary["arms"].items():
        print(name, *(r[k] for k in ("inactive_pct","helpers","hard_helpers","targets","hard_targets",
                                    "specs","lost","gained","hard_lost","queries_changed",
                                    "late_pairs_with_eligible_query","late_pairs_recalled")), r["lost_targets"])


if __name__=="__main__":
    main()
