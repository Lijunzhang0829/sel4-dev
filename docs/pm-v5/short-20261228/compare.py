"""Compare two Refine runs on the short run's active horizon. Run from worktree root."""
import hashlib
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

sys.path[:0] = [".", "docs/pm-v5/reuse-audit"]
import measure as m
from regen.v5.collaboration import collaboration


def read(path):
    return json.loads(path.read_bytes())


def count(pairs):
    return dict(edges=len(pairs), consumers=len({t for t, p in pairs}))


def sample(root, horizon, groups):
    result = read(root/"log/result.json")
    start = datetime.fromisoformat(result["started_at"]).timestamp()
    assert len(result["segments"]) == 1
    end = (start+horizon)*1e9
    with (root/"log/timeline.jsonl").open() as stream:
        events = [e for e in map(json.loads,stream) if e["utc_ns"] <= end]
    by = defaultdict(list)
    for e in events:
        by[e["event_type"]].append(e)
    selected = read(root/"log/cutoff/selected.json")
    stamps = {}
    for e in by["selection_committed"]:
        assert not (e["replaced"] or e["removed"])
        for t in e["added"]:
            assert e["versions"][t] == m.digest(selected[t])
            stamps[t] = e["utc_ns"]/1e9 - start
    sel = {t:selected[t] for t in stamps}
    detail = collaboration(events,sel)["details"]
    final, dec = detail["final"], detail["decisions"]
    report = dict(board=dict(details=[]), messages=dict(imports=[]))
    helpers = m.provider_helpers(sel, report, final, events)["details"]
    text = {t:m.tokens(v["aux"]+"\n"+v["proof"]) for t,v in sel.items()}
    named = defaultdict(set)
    requests = {e["event_id"]:e for e in by["retrieved"]}
    for d in dec:
        if (not d["superseded"] and m.verified_import(d) and
                "retrieved" in d["observed"] and d["name"] in text[d["target"]]):
            for event in d["evidence_events"]:
                if event in requests:
                    named[d["target"],d["provider"]].add(requests[event].get("ranking","legacy"))
    probes = {p["logical_target"] for p in by["probe_finished"] if p["status"]!="service_lost"}
    submitted = {t for e in by["job_submitted"] for t in e["target_ids"]}
    def metrics(ids):
        aux = {(r["target"],r["provider"]) for r in helpers if r["target"] in ids}
        retrieved = {(r["target"],r["provider"]) for r in helpers
                     if r["target"] in ids and r["prior_find_names"]}
        chains = {k for k in named if k[0] in ids}
        return dict(targets=len(ids), direct_edges=sum(len(sel[t]["imports"])+
            len(sel[t].get("libraries",[])) for t in ids), aux_named=count(aux),
            aux_prior_find=count(retrieved), same_attempt_named=count(chains),
            same_attempt_source=Counter("+".join(sorted(named[k])) for k in chains))
    res = dict(run=root.name, horizon=horizon, all=metrics(set(sel)),
        milestones={n:sum(v<=n for v in stamps.values()) for n in [1800,3600,5400,7200,horizon]},
        groups={k:dict(size=len(g), explored=len(probes&g), submitted=sorted(submitted&g),
                       selected=sorted(g&sel.keys())) for k,g in groups.items()})
    delayed = defaultdict(Counter)
    for e in by["job_deferred"]:
        for t in e["target_ids"]:
            if t not in sel and t in groups["high_probe"]:
                delayed[t][e["reason"]] += 1
    res["pending_high_probe"] = dict(delayed)
    res["commands"] = dict(parsed=sum("commands_total" in e for e in by["probe_finished"]),
        hit=sum(bool(e.get("commands_resumed")) for e in by["probe_finished"]),
        skipped=sum(e.get("commands_resumed",0) for e in by["probe_finished"]),
        total=sum(e.get("commands_total",0) for e in by["probe_finished"]))
    if by["board_assist_integrate"]:
        files = m.file_audit(root,sel,events,final)
        sizes = {e["file_hash"]:e["file_bytes"] for e in by["proof_file"]}
        def handoff(e,t,r):
            sha = e["file_hash"]
            folder = root/"work"/e["helper"]
            assert folder.parent == root/"work" and not folder.is_symlink()
            data = next(raw for path in folder.rglob("*") if path.is_file() and
                        not path.is_symlink() and path.stat().st_size == sizes[sha]
                        and hashlib.sha256(raw:=path.read_bytes()).hexdigest()==sha)
            text = data.decode().strip()
            consumers = [k for k,v in sel.items() if any(text in lib["aux"]
                         for lib in v.get("libraries", []))]
            return dict(assist=e["assist_id"], target=t, file_sha256=sha, length=len(data),
                        match=r["match"], declarations=len(m.declarations(text)),
                        library_consumers=sorted(consumers))
        res["assists"] = [
            handoff(e,t,r)
            for e in by["board_assist_integrate"] for t in e["target_ids"]
            for r in files["by_target"].get(t,{}).get("files",[])
            if r["file_sha256"]==e["file_hash"]]
    return res, set(sel), metrics


if __name__ == "__main__":
    short, baseline = map(Path,sys.argv[1:])
    span = read(short/"log/result.json")["consumed_total_seconds"]
    frozen = read(Path("docs/pm-v5/reuse-audit/historical_groups.json"))
    groups = {k:set(v) for k,v in frozen["groups"].items()}
    a,b = [read(p/"log/environment-manifest.json") for p in (short,baseline)]
    assert a["image_digest"] == b["image_digest"]
    assert (short/"task/benchmark.json").read_bytes()==(baseline/"task/benchmark.json").read_bytes()
    for key in ("model","reasoning_effort","resources","agent_threads","step_cache"):
        assert a["config"][key] == b["config"][key]
    runs = [sample(root,span,groups) for root in (short,baseline)]
    shared = runs[0][1] & runs[1][1]
    print(json.dumps([dict(res, common=metrics(shared)) for res,ids,metrics in runs],indent=2))
