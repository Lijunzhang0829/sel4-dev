"""Replay warm-002 against the fixed K0..K4 policies without issuing queries.

Run python3 -B docs/pm-v5/retirement/replicate.py from the repository root.
Write aggregate counts and changed reference IDs. The archived workspace and sessions stay read-only.
"""

from collections import Counter, defaultdict
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
RUN = ROOT / "reports/proofmason-refine-adaptive-a6-auto-8h-20261225-warm-002"
STATE = RUN / "work/state/refine"
sys.path.insert(0, str(ROOT / "regen/v5/work"))
sys.path.insert(0, str(HERE.parent / "reuse-20261226"))
import abstraction
import query_source
from board import declarations, terms
from library import digest, tokens
from native import libraries
from retirement import History, KINDS, POLICIES, Window


def recover():
    """Require a match at this particular invocation, even for repeated hashes."""
    rows = list(query_source._events(RUN))
    calls = list(query_source._matches(RUN, rows))
    if len(rows) != 599 or len(calls) != 580:
        raise ValueError("Expected the intact warm-002 event log and original per-thread sessions")
    total, found = Counter(r[2] for r in rows), Counter(k for k, _ in calls)
    text = dict(calls)
    result = {}
    for row in rows:
        key = row[2]
        if not found[key]:
            continue
        # _matches returns only a hash and its literal. Resolve partial groups
        # individually so that another call's matching hash cannot rescue a miss.
        if found[key] != total[key] and not list(query_source._matches(RUN, [row])):
            continue
        assert sha256(text[key].encode()).hexdigest() == key
        result[row] = text[key]
    assert len(result) == len(calls)
    return result


def entries(spec, provider, state, version, body):
    """Cache only currently visible declarations and the frozen contract heads."""
    listing = list(declarations(body))
    if provider in spec:
        contract = spec[provider]
        listing.insert(0, (contract["name"], contract["statement"]))
    for name, text in listing:
        head = re.split(r"(?m)^\s*(?:by|apply|proof)\b", text)[0] if provider in spec else text
        helper = state == "selected" and (provider not in spec or name != spec[provider]["name"])
        yield (provider, name, state, version), terms(head), terms(name), helper


def rank(history, pool, spec, event, query):
    target = next(iter(event["target_ids"]), None)
    explicit = terms(query)
    wanted = explicit | (terms(spec[target]["statement"]) if target else set())
    scored = []
    for p, records in pool.items():
        if p == target:
            continue
        for key, words, title, helper in records:
            score = len(wanted & words) + 3 * len(wanted & title)
            qs = len(explicit & words) + 3 * len(explicit & title)
            scored.append((key, score, qs, helper))

    # Before changing ranking, reproduce the full logged old result prefix.
    old = sorted((r for r in scored if r[1]), key=lambda r: (-r[1], r[0][2] != "selected", r[0][0]))
    expected = [(h["id"], h["name"], h["state"], h["version"], h["score"]) for h in event["hits"]]
    if [(*k, s) for k, s, _, _ in old[:len(expected)]] != expected:
        return None
    scored.sort(key=lambda r: (-r[2], -r[1], r[0][2] != "selected", r[0][0]))
    results = {}
    for policy in POLICIES:
        window = Window(history, policy, target)
        top = []
        for key, score, qs, helper in scored:
            if helper and not window.admit(key[:2], score, qs):
                continue
            if score and len(top) < 6:
                top.append(key[:3])
        results[policy] = (top, window.stats)
    return results


def replay(spec):
    texts = recover()
    archived = json.loads((STATE / "selected.json").read_bytes())
    history, current = History(len(spec)), {}
    pool = {p: list(entries(spec, p, "planned", None, "")) for p in spec}
    publications, jobs, submits, requests = {}, {}, {}, []
    counts = Counter()
    seen = set()
    with (RUN / "log/timeline.jsonl").open("rb") as stream:
        for i, data in enumerate(stream):
            e = json.loads(data)
            kind = e["event_type"]
            assert e["event_id"] not in seen
            seen.add(e["event_id"])
            if kind == "job_submitted":
                assert e["job_id"] not in jobs
                jobs[e["job_id"]] = i, e["thread_id"], e["target_ids"]
            elif kind == "board_share":
                p, = e["target_ids"]
                version = e["version"]
                body = json.loads((STATE / "drafts" / (version + ".json")).read_bytes())
                assert sha256(body.encode()).hexdigest() == version and p not in current
                pool[p] = list(entries(spec, p, "draft", version, body))
                counts["draft_events"] += 1
            elif kind == "selection_committed":
                assert not e["removed"] and not e["replaced"] and e["before"] == digest(current)
                assert "direct_dependencies" not in e
                # Bind each archived value to its committed version before using
                # its imports or exposing its text. Same-batch imports are legal.
                for t in e["added"]:
                    assert t not in current and digest(archived[t]) == e["versions"][t]
                    current[t] = archived[t]
                    submitted, thread, targets = jobs[e["job_id"]]
                    assert t in targets and thread and submitted < i
                    submits[t] = submitted, thread
                assert e["after"] == digest(current)
                deps = {}
                for t in e["added"]:
                    item = current[t]
                    deps[t] = {p: digest(current[p], "\n") for p in item["imports"]}
                    publications[t] = i
                    pool[t] = list(entries(spec, t, "selected", digest(item, "\n"), item["aux"]))
                    for p, lib in libraries(item).items():
                        deps[t][p] = p[8:]
                        if p not in publications:
                            publications[p] = i
                            pool[p] = list(entries(spec, p, "selected", p[8:], lib["aux"]))
                e["direct_dependencies"] = deps
                counts["commits_verified"] += 1
            if kind in KINDS:
                history.observe(e)
                assert not history.problem
            if kind != "retrieved":
                continue
            assert len(e["target_ids"]) <= 1
            target = next(iter(e["target_ids"]), None)
            group = "targeted" if target else "untargeted"
            counts[group] += 1
            key = e["thread_id"], e["utc_ns"], e["query_hash"]
            if key not in texts:
                continue
            counts[group + "_recovered"] += 1
            outcome = rank(history, pool, spec, e, texts[key])
            if outcome is None:
                continue
            counts[group + "_prefix_matched"] += 1
            requests.append((i, target, e["thread_id"], outcome))
    assert set(current) == history.accepted == set(spec) == set(archived)
    assert set(history.published) == set(publications)
    counts.update(contracts=len(spec), libraries=len(publications) - len(spec))
    return current, publications, submits, requests, counts


def references(spec, selected):
    """Apply abstraction.py's unique external helper-name proxy after ranking."""
    imports, names, local = {}, defaultdict(set), defaultdict(set)
    catalog = {p: lib for item in selected.values() for p, lib in libraries(item).items()}
    for p, item in (selected | catalog).items():
        imports[p] = set(item["imports"]) | set(libraries(item))
        if p in spec:
            local[p].add(spec[p]["name"])
        for kind, name, _ in abstraction.declarations(item["aux"]):
            local[p].add(name)
            if kind in abstraction.HELPERS:
                names[p].add(name)

    @lru_cache(None)
    def closure(p):
        return imports[p].union(*(closure(q) for q in imports[p]))

    for target, item in selected.items():
        words = tokens(item["aux"] + "\n" + item["proof"]) - local[target]
        by_name = defaultdict(set)
        for p in closure(target):
            for name in words & names[p]:
                by_name[name].add(p)
        for name, providers in by_name.items():
            if len(providers) == 1:
                yield target, next(iter(providers)), name


def metrics(rows, policy):
    total = Counter()
    for _, _, _, outcome in rows:
        top, stats = outcome[policy]
        total.update({k: stats[k] for k in ("eligible", "active", "dormant", "reactivated",
                                            "pressure", "matching", "suppressed_matches")})
        total["queries_changed"] += top != outcome["K0"][0]
    total["inactive"] = total["dormant"] - total["reactivated"]
    assert total["active"] + total["dormant"] == total["eligible"]
    assert total["suppressed_matches"] <= min(total["matching"], total["inactive"])
    return dict(total, queries=len(rows),
                inactive_pct=round(100 * total["inactive"] / total["eligible"], 2) if total["eligible"] else None,
                suppressed_matching_pct=round(100 * total["suppressed_matches"] / total["matching"], 2)
                                        if total["matching"] else None)


def evaluate(spec, cohort, selected, pub, submitted, requests, counts):
    high = set(cohort["groups"]["high_probe"])
    targeted = [r for r in requests if r[1]]
    valid = [r for r in targeted if r[0] < submitted[r[1]][0] and r[2] == submitted[r[1]][1]]
    untargeted = [r for r in requests if not r[1]]
    # Without target words every positive match has explicit evidence, so K4
    # must reinstate it irrespective of the total dormant count.
    assert all(outcome["K0"][0] == outcome["K4"][0] for _, _, _, outcome in untargeted)
    last = {target: i for i, target, _, _ in valid}
    refs = set(references(spec, selected))
    eligible = {(t, p, n) for t, p, n in refs if pub[p] < last.get(t, -1)}
    counts.update(valid_queries=len(valid), queried_targets=len(last),
                  hard_queried_targets=len(high & last.keys()), hard_targets=len(high),
                  references=len(refs), references_with_query=len(eligible),
                  hard_references_with_query=sum(t in high for t, _, _ in eligible))
    arms = {}
    for policy in POLICIES:
        reached = {(t, p, n) for i, t, _, outcome in valid for p, n, state in outcome[policy][0]
                   if state == "selected" and pub[p] < i} & refs
        assert reached <= eligible
        if policy == "K0":
            base = reached
        lost, gained = base - reached, reached - base
        arms[policy] = dict(helpers=len(reached), targets=len({t for t, _, _ in reached}),
                            hard_helpers=sum(t in high for t, _, _ in reached),
                            hard_targets=len({t for t, _, _ in reached if t in high}),
                            lost=len(lost), gained=len(gained),
                            hard_lost=sum(t in high for t, _, _ in lost),
                            hard_gained=sum(t in high for t, _, _ in gained),
                            lost_references=sorted(lost), gained_references=sorted(gained),
                            all_recovered=metrics(requests, policy),
                            untargeted=metrics(untargeted, policy),
                            targeted=metrics(targeted, policy), valid=metrics(valid, policy))
    return dict(run=RUN.name, benchmark_sha256=cohort["benchmark_sha256"], counts=counts, arms=arms,
                scope=[
                    "Recovered calls require their own nearest preceding thread-local literal and matching logged prefix.",
                    "K0..K4 use query-first generated top six. All other historical actions are fixed.",
                    "References require an unambiguous external name in final aux or proof, no local shadow, and a direct or transitive import.",
                    "Only requests after publication and before final submission from the submitting thread with that target count for reference recall.",
                    "The high-probe group was derived partly from warm-002. It is a descriptive subgroup.",
                    "Dormancy counts declaration-query pairs. No cost, semantic dependence or proof success effect is established.",
                    "Without a target, all positive matches contain explicit query terms, so K4 preserves every result.",
                    "The archived ledger includes a restart and unfinished events. No missing events are imputed."
                ])


def main():
    benchmark = (RUN / "task/benchmark.json").read_bytes()
    spec = {c["id"]: c for c in json.loads(benchmark)["contracts"]}
    cohort = json.loads((HERE.parent / "reuse-audit/historical_groups.json").read_bytes())
    assert sha256(benchmark).hexdigest() == cohort["benchmark_sha256"]
    report = evaluate(spec, cohort, *replay(spec))
    path = HERE / "replicate-warm-002.json"
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["counts"]))
    for policy, r in report["arms"].items():
        print(policy, r["helpers"], r["hard_helpers"], r["lost"], r["gained"], r["valid"]["inactive_pct"])


if __name__ == "__main__":
    main()
