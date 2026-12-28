"""Audit late references in reuse-001. Run python3 -B docs/pm-v5/retirement/lifecycle.py.

Only archive events and newly published manifest entries feed the prefix snapshots.
The final lexical reference table and historical difficulty group enter after replay.
"""
from collections import Counter, defaultdict
import csv
import hashlib
import json
from pathlib import Path
import re


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
RUN = ROOT / "reports/proofmason-refine-reuse-a6-auto-8h-20261226-001"
LABELS = HERE.parent / "reuse-20261226/abstraction.csv"
GROUPS = HERE.parent / "reuse-audit/historical_groups.json"
WINDOWS = ((50, 75), (50, 90), (60, 75), (65, 80), (70, 85), (70, 90),
           (75, 85), (75, 90), (75, 95), (80, 90), (80, 95), (85, 95), (90, 95))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False).encode()


def table(stem, rows):
    with (HERE / f"lifecycle-{stem}.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def replay():
    benchmark = (RUN / "task/benchmark.json").read_bytes()
    targets = {c["id"] for c in json.loads(benchmark)["contracts"]}
    timeline = (RUN / "log/timeline.jsonl").read_bytes()
    events = list(map(json.loads, timeline.splitlines()))
    assert all(e["campaign_id"] == RUN.name for e in events)
    assert len({e["event_id"] for e in events}) == len(events)
    inversions = sum(a["utc_ns"] > b["utc_ns"] for a, b in zip(events, events[1:]))
    events.sort(key=lambda e: e["utc_ns"])
    assert all(a["utc_ns"] < b["utc_ns"] and a["monotonic_ns"] < b["monotonic_ns"]
               for a, b in zip(events, events[1:]))
    meta = dict(run=RUN.name, events=len(events), append_order_inversions=inversions,
                timeline_sha256=sha(timeline), benchmark_sha256=sha(benchmark))
    pending = {i for window in WINDOWS for i in window}
    jobs, submitted, published, versions, attached, snapshots = {}, {}, {}, {}, {}, {}
    probes, queries, finds = defaultdict(list), defaultdict(list), defaultdict(list)
    queued, started, finished = {}, set(), set()
    signals = defaultdict(set)
    commits, head = 0, sha(encoded({}))
    for e in events:
        kind, when, thread = e["event_type"], e["utc_ns"], e["thread_id"]
        if kind == "job_submitted":
            assert e["job_id"] not in jobs and thread
            jobs[e["job_id"]] = e
        elif kind == "selection_committed":
            commits += 1
            assert not e["removed"] and not e["replaced"] and e["scope"] == "refine"
            assert e["selection_seq"] == commits and e["before"] == head
            head = e["after"]
            job = jobs[e["job_id"]]
            assert job["utc_ns"] < when and set(e["added"]) <= set(job["target_ids"])
            run = e["native_run_id"]
            assert re.fullmatch("[0-9a-f]{32}", run)
            inputs = json.loads((RUN / "work/state/refine/runs" / run / "manifest.json").read_bytes())["inputs"]
            for t in e["added"]:
                assert t in targets and t not in submitted
                item = inputs[t]
                assert sha(encoded(item)) == e["versions"][t]
                submitted[t] = job
                published[t] = when
                versions[t] = sha(encoded(item) + b"\n")
                attached[t] = {"Library_" + sha(encoded(lib)) for lib in item.get("libraries", [])}
                assert attached[t] == {p for p in e["direct_dependencies"][t] if p.startswith("Library_")}
                for p in attached[t]:
                    assert e["direct_dependencies"][t][p] == p[8:]
                    published.setdefault(p, when)
                    versions[p] = p[8:]
            # Store observed signals for unfinished consumers only. A provider-level
            # signal is (target, provider, None). No final target list is consulted.
            for pct in sorted(pending):
                if 100 * len(submitted) >= pct * len(targets):
                    current = {label: {key for key in keys if key[0] not in submitted}
                               for label, keys in signals.items()}
                    current["pins"] = set().union(*(current.get(k, set()) for k in
                        ("need", "decision", "library_read", "probe_dependency")))
                    current["pins_or_closure"] = current["pins"] | current.get("probe_closure", set())
                    snapshots[pct] = (len(submitted), when, current)
                    pending.remove(pct)
        elif kind in {"board_need", "board_unneed"}:
            t, = e["target_ids"]
            key = (t, e["provider"], None)
            if kind == "board_need":
                signals["need"].add(key)
            else:
                signals["need"].discard(key)
        elif kind in {"probe_queued", "probe_started", "probe_finished"}:
            t, pid = e["logical_target"], e["probe_id"]
            if kind == "probe_queued":
                assert pid not in queued and set(e["dependencies"]) <= set(e["closure"]) <= attached.keys()
                queued[pid] = t
                closure = set(e["closure"]).union(*(attached[p] for p in e["closure"]))
                signals["probe_dependency"].update((t, p, None) for p in e["dependencies"])
                signals["probe_closure"].update((t, p, None) for p in closure)
            elif kind == "probe_started":
                assert queued[pid] == t and pid not in started
                started.add(pid)
                probes[t].append((when, thread, e["probe_purpose"]))
            else:
                assert queued[pid] == t and pid in started and pid not in finished
                finished.add(pid)
        elif kind == "retrieved":
            t, = e["target_ids"]
            queries[t].append((when, thread))
            for rank, h in enumerate(e["hits"], 1):
                p, n = h["id"], h["name"]
                assert (p in versions) == (h["state"] == "selected")
                if p in versions:
                    assert h["version"] == versions[p]
                    finds[p, n, t].append((when, thread, rank))
                    signals["find"].add((t, p, n))
                    signals["find_provider"].add((t, p, None))
                    if rank <= 6:
                        signals["find_top6"].add((t, p, n))
        elif kind == "worker_handoff":
            for h in e["hints"]:
                p = h["id"]
                assert versions[p] == h["version"]
                for t in e["target_ids"]:
                    signals["handoff_provider"].add((t, p, None))
                    if "name" in h:
                        signals["handoff_name"].add((t, p, h["name"]))
        elif kind == "library_read":
            t, = e["target_ids"]
            p = e["provider"]
            assert versions[p] == e["version"]
            signals["library_read"].add((t, p, None))
        elif kind == "helper_decision" and e["choice"] in {"import", "template"}:
            t, = e["target_ids"]
            p = e["provider"]
            if p and p != "-":
                assert versions.get(p) == e["version"]
                signals["decision"].add((t, p, e["name"] or None))
    assert set(submitted) == targets and not pending
    assert len(started) == 7078 and queued.keys() == started == finished
    meta.update(commits=commits, targets=len(targets), libraries=len(versions) - len(targets),
                probes_started=len(started), queries=sum(map(len, queries.values())))
    return meta, snapshots, published, submitted, probes, queries, finds


def evaluate(snapshots, published, submitted, rows, high):
    # Labels are ambiguous-name-filtered external references, never online pins.
    refs = {(p, n, t) for (p, n), row in rows.items() for t in row["consumer_ids"].split("|") if t}
    eligible = {(p, n, t) for (p, n), row in rows.items() for t in row["later_consumer_ids"].split("|") if t}
    sent = {t: job["utc_ns"] for t, job in submitted.items()}
    assert eligible == {(p, n, t) for p, n, t in refs if published[p] < sent[t]}
    assert (len(rows), len(refs), len(eligible)) == (2897, 1550, 1405)
    windows, signals = [], []
    for left, right in WINDOWS:
        count_a, a, _ = snapshots[left]
        count_b, b, observed = snapshots[right]
        old = {key for key in rows if published[key[0]] <= a}
        pool = {key for key in rows if published[key[0]] <= b}
        quiet = old - {(p, n) for p, n, t in refs if a < sent[t] <= b}
        recent = old - quiet
        later = {(p, n) for p, n, t in refs if sent[t] > b}
        late = {(p, n, t) for p, n, t in refs if (p, n) in quiet and sent[t] > b}
        names = {(p, n) for p, n, _ in late}
        assert quiet & later == names
        targets = {t for _, _, t in late}
        retained = {}
        for label, keys in sorted(observed.items()):
            # A signal on any unfinished target can keep a name in the global
            # index. Same-target matches are reported separately.
            marked = {(p, n) for t, p, n in keys}
            kept = {key for key in pool if key in marked or (key[0], None) in marked}
            retained[label] = kept
            if (left, right) == (75, 90):
                same = {(p, n, t) for p, n, t in late if (t, p, n) in keys or (t, p, None) in keys}
                signals.append(dict(signal=label, retained_of_pool=len(kept), retained_of_quiet=len(quiet & kept),
                                    protected_names=len(names & kept),
                                    protected_pairs=sum((p, n) in kept for p, n, _ in late),
                                    same_target_names=len({(p, n) for p, n, _ in same}), same_target_pairs=len(same)))
        windows.append(dict(start_pct=left, end_pct=right, start_accepted=count_a, end_accepted=count_b,
                            start_utc_ns=a, end_utc_ns=b, start_names=len(old), end_names=len(pool),
                            quiet_names=len(quiet), late_names=len(names), late_pairs=len(late),
                            recent_names=len(recent), recent_later_names=len(recent & later),
                            quiet_later_pct=round(100 * len(names) / len(quiet), 2) if quiet else None,
                            recent_later_pct=round(100 * len(recent & later) / len(recent), 2) if recent else None,
                            late_targets=len(targets), high_probe_targets=len(targets & high),
                            high_probe_pairs=sum(t in high for _, _, t in late),
                            pinned_names=len(names & retained["pins"]),
                            pinned_or_closure_names=len(names & retained["pins_or_closure"])))
        if (left, right) == (75, 90):
            primary = late
            assert (count_a, count_b, len(quiet), len(names), len(late), len(targets)) == (216, 259, 476, 57, 65, 6)
            assert targets <= high and late <= eligible
    return windows, signals, sorted(primary)


def main():
    meta, snapshots, pub, jobs, probes, queries, finds = replay()
    cohort = json.loads(GROUPS.read_bytes())
    assert meta["benchmark_sha256"] == cohort["benchmark_sha256"]
    meta.update(abstraction_sha256=sha(LABELS.read_bytes()), groups_sha256=sha(GROUPS.read_bytes()))
    with LABELS.open(encoding="utf-8") as f:
        rows = {(r["provider"], r["name"]): r for r in csv.DictReader(f)}
    windows, signals, late = evaluate(snapshots, pub, jobs, rows, set(cohort["groups"]["high_probe"]))
    a, b = snapshots[75][1], snapshots[90][1]
    details, work = [], []
    for p, n, t in late:
        row = rows[p, n]
        job = jobs[t]
        end = job["utc_ns"]
        assert pub[p] <= a < b < end < pub[t]
        earlier = [u for u in row["consumer_ids"].split("|") if jobs[u]["utc_ns"] <= a]
        prior = [u for u in earlier if pub[p] < jobs[u]["utc_ns"]]
        assert all(pub[u] < end for u in earlier)
        hits = [(dt, thread, rank) for dt, thread, rank in finds[p, n, t] if pub[p] < dt < end]
        same = [(dt, rank) for dt, thread, rank in hits if thread == job["thread_id"]]
        calls = [dt for dt, thread in queries[t] if pub[p] < dt < end and thread == job["thread_id"]]
        details.append(dict(provider=p, name=n, target=t, published_utc_ns=pub[p], submitted_utc_ns=end,
                            accepted_utc_ns=pub[t], direct=int(t in row["direct_consumer_ids"].split("|")),
                            prior_submitted="|".join(earlier), prior_after_publication="|".join(prior),
                            prior_accepted="|".join(u for u in earlier if pub[u] <= a),
                            prior_accepted_after_publication="|".join(u for u in prior if pub[u] <= a),
                            calls_by_end=sum(dt <= b for dt in calls), calls_before_submit=len(calls),
                            first_hit_any_thread_utc_ns=min((h[0] for h in hits), default=""),
                            first_hit_submit_thread_utc_ns=min((h[0] for h in same), default=""),
                            best_rank_submit_thread=min((rank for _, rank in same), default="")))
    for t, pairs in sorted(Counter(t for _, _, t in late).items()):
        job = jobs[t]
        for scope in ("any", "submit_thread"):
            active = [dt for dt, thread, _ in probes[t] if dt < job["utc_ns"]
                      and (scope == "any" or thread == job["thread_id"])]
            work.append(dict(target=t, pairs=pairs, scope=scope, first_probe_started_utc_ns=min(active, default=""),
                             probes_by_start=sum(dt <= a for dt in active), probes_by_end=sum(dt <= b for dt in active),
                             probes_before_submit=len(active), submitted_utc_ns=job["utc_ns"]))
    summary = dict(providers=len({p for p, _, _ in late}), direct_pairs=sum(d["direct"] for d in details),
                   library_names=len({(p, n) for p, n, _ in late if p.startswith("Library_")}))
    for field in ("prior_submitted", "prior_after_publication", "prior_accepted", "prior_accepted_after_publication"):
        summary[field] = len({(d["provider"], d["name"]) for d in details if d[field]})
    for field in ("first_hit_any_thread_utc_ns", "first_hit_submit_thread_utc_ns"):
        summary[field] = {k: sum(bool(d[field]) and d[field] <= limit for d in details)
                          for k, limit in (("pairs_by_start", a), ("pairs_by_end", b), ("pairs_before_submit", float("inf")))}
    for field in ("calls_by_end", "calls_before_submit"):
        summary[field] = sum(bool(d[field]) for d in details)
    meta.update(primary=summary, units=dict(
        windows="First complete commit at or above each percentage. Names are (provider, name). Quiet means no external "
                "reference by a finally accepted job submitted in (start, end]. Late jobs were submitted after end.",
        labels="Lexical references only. Counts do not establish dependency, discovery, causality or proof success.",
        prior="Other referencing jobs submitted by start, optionally also accepted by start. After-publication requires "
              "provider acceptance strictly before their submission. Includes all threads.",
        signals="At end across unfinished targets. Independent alternatives overlap. Provider signals keep all its names. "
                "Same-target columns require a signal from the eventual consumer. No difficulty labels used to protect names.",
        pins="Outstanding board needs, queued direct probe dependencies, library reads, and import/template intentions. "
             "An intention can precede publication. Closure adds queued transitive dependencies and their attached libraries.",
        find="Actual selected hits with matching version. Handoffs are separate and may be multi-target. Calls and ranks "
             "use the final submitter thread after publication and strictly before submission. First hits also show all threads.",
        probes="probe_started by logical target, all purposes, strictly before submission. Blank means unobserved."))
    table("57", [dict(provider=p, name=n, target=t) for p, n, t in late])
    for stem, data in (("windows", windows), ("signals", signals), ("exposures", details), ("probes", work)):
        table(stem, data)
    (HERE / "lifecycle-summary.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
