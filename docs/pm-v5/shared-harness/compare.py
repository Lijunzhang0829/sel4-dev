"""Compare archived ProofMason v5 campaigns with schema2 attribution."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_bytes())


def lines(path):
    with path.open() as f:
        for line in f:
            yield json.loads(line)


def summarize(run):
    result = read(run/"log/result.json")
    analysis = run/"analysis"
    summary = read(analysis/"schema2.json")
    evidence = analysis/"evidence"
    names = {r["id"]:r["name"] for r in read(run/"task/benchmark.json")["contracts"]}
    choices = list(lines(evidence/"decisions.jsonl"))
    paths = [p for p in lines(evidence/"knowledge_paths.jsonl") if p["helper"]]
    matched = {e["event"] for p in paths for e in p["exposures"] if e["route"] == "find"}
    used = {r for d in choices if d["version_bound_import"] for r in d["receipts"]}
    totals, modes, linked, outputs, channel, stages = [Counter() for _ in range(6)]
    actors = defaultdict(Counter)
    exposure = defaultdict(set)
    decisions = Counter()
    events = {}
    searches = {}
    for i, x in enumerate(lines(run/"log/timeline.jsonl")):
        k = x["event_type"]
        totals[k] += 1
        who = x.get("agent_id")
        actors[who][k] += 1
        if k == "retrieved":
            event = x["event_id"]
            mode = x["ranking"]
            modes[mode] += 1
            actors[who]["find_"+mode] += 1
            outputs[mode] += x["output_bytes"]
            searches[event] = mode
            if event in matched:
                linked[mode] += 1
            if event in used:
                stages["find_with_bound_import_decision"] += 1
            if not x["hits"]:
                stages["empty_hits"] += 1
            if x["receipt"]:
                stages["with_receipt"] += 1
            for origin in {h.get("origin","generated") for h in x["hits"]}:
                stages["returns_"+origin] += 1
            selected = [h for h in x["hits"] if h.get("origin", "generated") == "generated"
                        and h.get("state") == "selected"]
            if selected:
                stages["returns_selected"] += 1
            if any(h["id"] in names and names[h["id"]] != h["name"] for h in selected):
                stages["returns_selected_aux"] += 1
            if x["example_limit"]:
                stages["examples_requested"] += 1
        if k == "helper_decision":
            decisions[x["choice"]] += 1
        if k == "board_view":
            channel[x["view"]] += 1
        if k in ("proof_file", "peer_exchange"):
            channel[k+"_"+str(x.get("action"))] += 1
        if k in ("provider_read", "retrieved", "library_read", "board_need", "job_submitted"):
            events[x["event_id"]] = i
    assert totals["retrieved"] == summary["counts"]["retrievals"] and matched <= searches.keys()
    assert len(choices) == totals["helper_decision"]
    first = Counter()
    for path in paths:
        hits = path["exposures"]
        routes = {e["route"] for e in hits}
        exposure["named"].add(path["target"])
        for route in routes:
            exposure[route].add(path["target"])

        if "find" in routes and "show" in routes:
            first["both"] += 1
            times = {r:min(events[e["event"]] for e in hits if e["route"] == r)
                     for r in ("show","find")}
            first[min(times,key=times.get)+"_first"] += 1
        elif "find" in routes:
            first["find_only"] += 1
        elif "show" in routes:
            first["show_only"] += 1
        else:
            first["neither"] += 1
    exposure["show_without_find"] = exposure["show"] - exposure["find"]
    assert len(paths) == summary["knowledge_access"]["helper_bindings"]["named"]
    raw = read(analysis/"collaboration.json")
    return dict(run=run.name, generation_seconds=result["generation_seconds"],
                usage=read(run/"log/usage-0001.json"), validation=result["validation_status"],
                events=totals, operations=channel, modes=modes, find_output_bytes=outputs,
                find_stages=stages, find_exposing_final_helper=linked,
                decisions=decisions, decision_summary=summary["choices"],
                helper_route_order=first, helper_targets={k:len(v) for k,v in exposure.items()},
                schema_counts=summary["counts"], access=summary["knowledge_access"],
                collaboration=raw["totals"], native_sends=raw["native_messages"]["send_calls"],
                groups=summary["groups"], actors={k:v for k,v in actors.items() if k})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("codex", type=Path)
    parser.add_argument("proofmason", type=Path)
    args = parser.parse_args()
    runs = [args.codex, args.proofmason]
    manifests = [read(p/"manifest.json") for p in runs]
    if {k for k in set().union(*manifests) if manifests[0].get(k)!=manifests[1].get(k)} - {"task/PROMPT.md"}:
        raise ValueError("Different harness or benchmark")
    print(json.dumps([summarize(run) for run in runs], indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
