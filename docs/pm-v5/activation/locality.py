"""Trace-driven locality estimates. No proof material goes into model input."""
from collections import Counter, defaultdict
import csv
import json
from hashlib import sha256

import inventory as inv

D = inv.HERE
CAPACITIES = (1, 4, 8, 16, 32, 64)
GROUPS = json.loads((D.parent / "reuse-audit/historical_groups.json").read_bytes())["groups"]


def replay():
    raw = (inv.ROOT / "log/timeline.jsonl").read_bytes()
    assert sha256(raw).hexdigest() == json.loads((D.parent / "substitution/assumptions.json").read_bytes())["timeline_sha256"]
    events = sorted(map(json.loads, raw.splitlines()), key=lambda e: e["utc_ns"])
    spec = {s["id"]: s for s in json.loads((inv.ROOT / "task/benchmark.json").read_bytes())["contracts"]}
    statements = {t: s["statement"] for t, s in spec.items()}
    done = {e["probe_id"]: e for e in events if e["event_type"] == "probe_finished"
            and e["probe_purpose"] in ("proof", "helper")}
    screens = inv.Screens({e["thread_id"] for e in done.values()})
    archive = inv.Archive(spec)
    trace = []
    entered, recommendations, recent = {}, [], defaultdict(list)
    resumed = {pid: bool(e.get("commands_resumed") or e.get("resumed_segments"))
               for pid, e in done.items()}
    counts = Counter(probes=len(done), probe_resumed=sum(resumed.values()))
    for e in events:
        kind = e["event_type"]
        if kind == "selection_committed":
            archive.publish(e)
        elif kind == "board_share":
            archive.share(e)
        elif kind == "library_read":
            t, = e["target_ids"]
            provider = e["provider"]
            assert archive.versions[provider] == e["version"]
            trace.append(("library_read", e, t, [(provider, e["version"], "")], False))
        elif kind == "probe_queued" and e["probe_id"] in done:
            pid = e["probe_id"]
            thread, target = e["thread_id"], e["logical_target"]
            pool = recent[thread]
            if target in spec and (thread, target) not in entered:
                entered[thread, target] = e
                for rank, (provider, version, name) in enumerate(pool, 1):
                    if provider != target and target not in archive.closure(provider):
                        recommendations.append((e, rank, provider, version, name))
            parts, body = inv.ci.read_request(e)
            manual = inv.ci.manual_prefix(e, parts, archive.entries, statements)
            keys = []
            for text in [*manual, body]:
                bindings = inv.bindings(text)
                inv.later_references(text, bindings)
                for a in bindings:
                    counts["bindings"] += 1
                    v = inv.decide(archive, screens, e, a)
                    if not (v["display"] and v["same_body"]):
                        continue
                    counts["display_match"] += 1
                    if a["referenced"]:
                        keys.append((v["provider"], v["version"], a["name"]))
            if keys:
                # Each name appears at most once per request. Probe the previous
                # state first; siblings in this request cannot hit each other.
                trace.append(("binding", e, e["logical_target"], list(dict.fromkeys(keys)), resumed[pid]))
                for key in dict.fromkeys(keys):
                    if archive.candidates[key[2]][key[0]][1] != "aux":
                        continue
                    if key in pool:
                        pool.remove(key)
                    pool.insert(0, key)
    assert (counts["probes"], counts["bindings"], counts["display_match"]) == (4270, 14524, 4133)
    return trace, counts, entered, recommendations


def score_suggestions(entered, recommendations):
    """Score a one-time suggestion before the first Proof/Helper input.
    Only this evaluation uses the accepted target's author and citations."""
    *_, submitted, published, _events = inv.ci.read()
    with (D.parent / "substitution/reference-paths.csv").open() as src:
        labels = {(r["target"], r["provider"], r["name"]) for r in csv.DictReader(src)}
    assert len(labels) == 1550
    eligible = {t: e["utc_ns"] for (thread,t),e in entered.items()
                if thread == submitted[t]["thread_id"] and e["utc_ns"] < submitted[t]["utc_ns"]}
    expected = {(t,p,n) for t,p,n in labels if t in eligible and published[p] < eligible[t]}
    rows = []
    for e, rank, p, v, n in recommendations:
        t = e["logical_target"]
        if eligible.get(t) != e["utc_ns"]:
            continue
        assert published[p] < eligible[t]
        rows.append(dict(target=t, actor=e["agent_id"], event=e["probe_id"], rank=rank,
                         provider=p, version=v, name=n, cited=int((t,p,n) in expected)))
    inv.save("suggestions.csv", rows)
    result = {}
    for label, scope in [("all", set(eligible)), ("high", set(GROUPS["high_probe"])),
                         ("core", set(GROUPS["both"]))]:
        out = dict(targets=len(set(eligible) & scope), available=sum(t in scope for t,_,_ in expected))
        for k in (*CAPACITIES, "infinite"):
            shown = [r for r in rows if r["target"] in scope and (k=="infinite" or r["rank"]<=k)]
            out[k] = dict(shown=len(shown), cited=sum(r["cited"] for r in shown),
                          shown_targets=len({r["target"] for r in shown}),
                          cited_targets=len({r["target"] for r in shown if r["cited"]}))
        print("suggestions",label,out["targets"],out["available"],out[8],out["infinite"])
        result[label] = out
    return result


def simulate(trace, shared=False):
    recent = defaultdict(list)
    seen = set()
    rows = []
    for kind, e, t, keys, resumed in trace:
        thread = e["thread_id"]
        pool = recent[kind, "*" if shared else thread]
        for key in keys:
            first = (kind, thread, t, key) not in seen
            rank = pool.index(key) + 1 if key in pool else 0
            rows.append(dict(stream=kind, event=e.get("probe_id") or e["event_id"], target=t,
                             actor=e["agent_id"], provider=key[0], version=key[1], name=key[2],
                             first=int(first), rank=rank, resumed=int(resumed) if kind=="binding" else "",
                             high=int(t in GROUPS["high_probe"]), core=int(t in GROUPS["both"])))
            seen.add((kind, thread, t, key))
        for key in keys:
            if key in pool:
                pool.remove(key)
            pool.insert(0, key)
    return rows


def stats(rows, field="rank"):
    result = {}
    for n in (*CAPACITIES, "infinite"):
        hits = [r for r in rows if r[field] and (n == "infinite" or r[field] <= n)]
        result[n] = dict(hits=len(hits), targets=len({r["target"] for r in hits}),
                         resumed=sum(r["resumed"] or 0 for r in hits))
    return dict(n=len(rows), targets=len({r["target"] for r in rows}), by_capacity=result)


def main():
    trace, counts, entered, recommendations = replay()
    rows = simulate(trace)
    for r, other in zip(rows, simulate(trace, shared=True), strict=True):
        assert r["event"] == other["event"] and r["name"] == other["name"]
        r["shared_rank"] = other["rank"]
    assert sum(r["stream"] == "library_read" for r in rows) == 142
    inv.save("locality.csv", rows)
    out = dict(counts=counts, suggestions=score_suggestions(entered, recommendations))
    for stream in ("library_read", "binding"):
        group = [r for r in rows if r["stream"] == stream]
        first = [r for r in group if r["first"]]
        out[stream] = dict(all=stats(group), first=stats(first), repeat=stats([r for r in group if not r["first"]]),
                           first_high=stats([r for r in first if r["high"]]),
                           first_core=stats([r for r in first if r["core"]]),
                           shared_first=stats(first, "shared_rank"))
        for label, values in out[stream].items():
            print(stream, label, values["n"], values["targets"],
                  [h["hits"] for h in values["by_capacity"].values()], values["by_capacity"][8])
    (D / "locality.json").write_text(json.dumps(out, indent=2)+"\n")


if __name__ == "__main__":
    main()
