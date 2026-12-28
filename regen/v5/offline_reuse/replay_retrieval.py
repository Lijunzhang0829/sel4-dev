"""Check live find results against the frozen, time-ordered retrieval study.

No model, prover or writes. Requires the original baseline's local query archive.
Only aggregate results are printed. Never use the final selection as the search pool.
"""
import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve()
DOCS = HERE.parents[3]/"docs/pm-v5"
STUDY = DOCS/"reuse-20261226"
sys.path[:0] = [str(HERE.parents[1]/"work"), str(STUDY)]
from board import Board
from statements import named_statements, statement_body
from native import Inventory, libraries, tr, require
from query_source import recover


def read(p):
    return json.loads(p.read_bytes())


def replay(base, home):
    frozen = read(DOCS/"reuse-audit/historical_groups.json")
    inv = Inventory.__new__(Inventory)
    inv.home, inv.scope = home, "refine"
    inv.spec = read(base/"task/benchmark.json")
    inv.by_id = {r["id"]:r for r in inv.spec["contracts"]}
    board = Board(inv)
    data = dict(owners={}, drafts={})
    events = list(map(json.loads,(base/"log/timeline.jsonl").read_bytes().splitlines()))
    queries = {e["query_hash"] for e in events if e["event_type"]=="retrieved"}
    lookup = recover(base, queries)
    require(queries == lookup.keys() and len(queries)==252, "Missing archived query history")
    pub, jobs, submitted, selected = {}, {}, {}, {}
    exposure = defaultdict(list)
    # Retrospective positive controls only. Take the later proposition as a query;
    # none of the later proof body, graph or selections enter the search corpus.
    with (STUDY/"local-priority.csv").open() as f:
        controls = {r["first_local_event"]:r for r in csv.DictReader(f)}
    labels = read(base/"log/cutoff/selected.json")
    matched = []
    total = 0
    for i,e in enumerate(events):
        op = e["event_type"]
        if op == "job_submitted":
            jobs[e["job_id"]] = i, e["thread_id"]
        if op == "selection_committed":
            require(not e["removed"] and not e["replaced"], "Expected append-only campaign")
            run = e["native_run_id"]
            inputs = read(base/"work/state/refine/runs"/run/"manifest.json")["inputs"]
            for t in e["added"]:
                item = inputs[t]
                require(tr.fingerprint(item)==e["versions"][t], "Publication mismatch")
                selected[t] = item
                submitted[t] = jobs[e["job_id"]]
                pub[t] = i
                for lib in libraries(item):
                    pub.setdefault(lib,i)
        if op == "board_share":
            t, = e["target_ids"]
            version = e["version"]
            text = read(base/"work/state/refine/drafts"/(version+".json"))
            data["drafts"][t] = dict(text=text,version=version)
        if e["event_id"] in controls:
            r = controls[e["event_id"]]
            t = r["target"]
            raw = dict(named_statements(labels[t]["aux"]))[r["name"]]
            statement = statement_body(raw)
            hits = board.find("", t, 6, snapshot=(data,selected), statement=statement)
            found = [(pos,h["statement_match"]) for pos,h in enumerate(hits,1)
                     if h["id"]==r["source"] and h["name"]==r["source_name"]]
            matched.append((t,r["name"],found))
        if op == "retrieved":
            t, = e["target_ids"]
            total += 1
            hits = board.find(lookup[e["query_hash"]], t, 6, snapshot=(data,selected))
            exposure[t,e["thread_id"]].append((i, {(h["id"],h["name"]):pos
                for pos,h in enumerate(hits,1) if h["state"]=="selected"}))
    require(total==355, "Incomplete replay")
    require(len(matched)==7 and all(any(k<=3 and tag=="same_tokens" for k,tag in hits)
                                    for _,_,hits in matched), "Missed duplicate positive control")
    print("Post-hoc duplicates",matched)
    print("Replayed",total,"queries")
    for table in ("pairs","specs"):
        with (STUDY/f"recall-{table}.csv").open() as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            t,p,n = r["target"], r["provider"], r["name"]
            limit, thread = submitted[t]
            ranks = [x[p,n] for i,x in exposure[t,thread] if pub[p]<i<limit and (p,n) in x]
            require(min(ranks,default=0)==int(r["mixed_query"]), "Offline ranking mismatch for "+t)
        for group in ("all","high_probe","both"):
            ids = inv.by_id if group=="all" else frozen["groups"][group]
            scope = [r for r in rows if int(r["calls"]) and r["target"] in ids]
            print(table,group,len(scope),{m:sum(int(r[m])>0 for r in scope)
                                        for m in ("actual","mixed_query")})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    with tempfile.TemporaryDirectory() as tmp:
        replay(parser.parse_args().base,Path(tmp))
