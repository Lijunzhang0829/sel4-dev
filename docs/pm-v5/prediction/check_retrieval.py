"""Check production T+R and T+R+E on the frozen six-slot generated-helper experiment.

Run python3 -B docs/pm-v5/prediction/check_retrieval.py with the same archive
and original find tool records as queries.py. E uses prior simulated returns and
recorded library reads per thread. Hold all user actions fixed. No new proofs
or foundation hits are simulated. Only aggregate results go to stdout.
"""
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
from regen.v5.work.knowledge_graph import rerank
# queries imports the frozen lexical replay with its CSV writer disabled.
from queries import Index, load, original
from replay import REFS

LIMIT = 6


def pool(position, target, query):
    explicit = original.terms(query)
    words = explicit | original.terms(original.spec[target]["statement"])
    rows = [dict(id=c.p, name=c.n, state=c.state, version=c.version, kind=c.kind,
                 score=score, query_score=original.score(c, explicit))
            for c in original.pool(position, target) if (score := original.score(c, words))]
    return sorted(rows, key=lambda h: (-h["query_score"], -h["score"], h["state"] != "selected", h["id"]))


def slate(hits):
    return [(h["id"], h["name"], h["state"]) for h in hits[:LIMIT]]


def offline(index, target, hits):
    """The TR branch of queries.run without opening tool output histories."""
    ranks, _ = index.rank(target, set(), set(), [], set())
    priority = {index.docs[i]: j for j, i in enumerate(ranks.get("TR", ()))}

    def helper(h):
        return h["state"] == "selected" and (h["id"], h["name"]) in index.address

    ranked = iter(sorted(filter(helper, hits), key=lambda h: (
        -h["query_score"], priority.get((h["id"], h["name"]), len(priority)))))
    return slate([next(ranked) if helper(h) else h for h in hits[:LIMIT]])


def replay(home):
    events, spec, timeline_hash = load()
    index = Index(spec)
    inv = SimpleNamespace(by_id=spec, home=home)
    requests = {q["event_id"]: q for q in original.queries}
    selected, lists = {}, {}
    exposed = defaultdict(set)
    reads = 0
    exact_differences = 0
    for event in events:
        if event["event_type"] == "selection_committed":
            index.accept(event)
            selected.update((p, index.a.entries[p]) for p in event["added"])
        elif event["event_type"] == "library_read":
            provider, version = event["provider"], event["version"]
            assert provider == "Library_" + version and provider in index.known
            exposed[event["thread_id"]].update((p, name, version) for p, name in index.address if p == provider)
            reads += 1
        elif event["event_type"] == "retrieved":
            q = requests[event["event_id"]]
            position = q["i"]
            target, = q["target_ids"]
            assert index.known == {p for p, i in original.pub.items() if i < position}
            query = original.query_text[q["query_hash"]]
            hits = pool(position, target, query)
            reference = offline(index, target, hits)
            proposed, info = rerank(inv, selected, target, hits, LIMIT, "discover", query=query)
            assert not info.get("fallback"), position
            assert Counter(map(id, proposed)) == Counter(map(id, hits)), position
            exact = query.strip().split(".")[-1]
            for old, new in zip(hits, proposed):
                if old is not new:
                    assert old["state"] == new["state"] == "selected", position
                    assert old["query_score"] == new["query_score"], position
                    assert old["kind"] != "spec" and old["name"] != exact, position
            seen = exposed[q["thread_id"]]
            reuse, stats = rerank(inv, selected, target, hits, LIMIT, "reuse", exposed=seen, query=query)
            assert not stats.get("fallback") and stats["graph"]["snapshot_hash"] == info["graph"]["snapshot_hash"]
            assert [h["query_score"] for h in reuse] == [h["query_score"] for h in hits]
            seen.update((h["id"], h["name"], h["version"]) for h in reuse[:LIMIT] if h["state"] == "selected")
            lists[position] = dict(K0=slate(hits), offline_TR=reference,
                                   production_TR=slate(proposed), production_TRE=slate(reuse))
            if reference != slate(proposed):
                # Only the exact-name guard uses query. Keep the lexical scores fixed.
                unlocked, _ = rerank(inv, selected, target, hits, LIMIT, "discover")
                exact_differences += slate(unlocked) == reference
    assert len(lists) == len(requests)
    return lists, dict(timeline_sha256=timeline_hash, requests=len(lists), generated_slots=LIMIT, library_reads=reads,
                       matching_slates=sum(v["offline_TR"] == v["production_TR"] for v in lists.values()),
                       differences_explained_by_exact_name=exact_differences)


def evaluate(lists):
    """Score unique target/provider/name triples after all predictions are frozen."""
    valid = {}
    for q in original.queries:
        target, = q["target_ids"]
        job = original.submitted[target]
        if q["thread_id"] == job["thread_id"] and q["i"] < job["i"]:
            valid[q["i"]] = target
    with REFS.open() as f:
        labels = {(r["target"], r["provider"], r["name"]) for r in csv.DictReader(f)}
    gold = {k for k in labels if any(t == k[0] and original.pub[k[1]] < i for i, t in valid.items())}
    groups = json.loads((HERE.parent / "reuse-audit/historical_groups.json").read_bytes())["groups"]
    cohorts = dict(all=set(valid.values()), high_probe=set(groups["high_probe"]), core=set(groups["both"]))
    hits, stats = {}, {}
    for policy in ("K0", "offline_TR", "production_TR", "production_TRE"):
        found = hits[policy] = {(t, p, n) for i, t in valid.items()
                                for p, n, state in lists[i][policy] if state == "selected"} & gold
        stats[policy] = dict(changed_requests=sum(lists[i][policy] != lists[i]["K0"] for i in valid))
        for group, targets in cohorts.items():
            available = {k for k in gold if k[0] in targets}
            observed = found & available
            baseline = hits["K0"] & available
            stats[policy][group] = dict(available=len(available), hits=len(observed),
                                        targets_hit=len({k[0] for k in observed}),
                                        gains=len(observed - baseline), losses=len(baseline - observed))
    return dict(requests=len(valid), targets=len(set(valid.values())), policies=stats,
                references_differing_from_offline_TR=len(hits["production_TR"] ^ hits["offline_TR"]))


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        lists, checks = replay(Path(tmp))
    print(json.dumps(dict(all_requests=checks, same_thread_before_submission=evaluate(lists)), indent=2))
