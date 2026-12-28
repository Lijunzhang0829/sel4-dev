"""Retrospective stress test on the first named rewrite line per target.

The label is used only to select a diagnostic cohort. All prefix names are
tested. The original line and which name it used are withheld from Isabelle.
"""
from pathlib import Path
import argparse
from collections import Counter
import json
import re
import shutil
from score import parse, read, local, controls_failed, candidates, SUCCESS, stats
from prepare import request


def select(run,work):
    rows = read(work/"inputs/index.json")["rows"]
    labels = read(work/"inputs/holdout.json")
    queued = {e["probe_id"]:e for e in map(json.loads,(run/"log/timeline.jsonl").read_bytes().splitlines())
              if e["event_type"]=="probe_queued"}
    chosen = {}
    out = work/"simp"
    out.mkdir()
    for r in rows:
        key = r["id"]
        if r["target"] in chosen or not labels.get(key,{}).get("next_names"):
            continue
        _,_,body = request(run,queued[r["probe"]])
        line = body[r["pos"]:].splitlines()[0]
        if not re.search(r"\b(?:simp|subst|clarsimp|simp_all)\b", line):
            continue
        chosen[r["target"]] = key
        for ext in (".input",".names"):
            shutil.copyfile(work/"inputs"/str(r["lane"])/(key+ext),out/(key+ext))
    (out/"index").write_text("\n".join(chosen.values()))
    print("Targets",len(chosen))


def score(work,out):
    ids=(work/"simp/index").read_text().splitlines()
    rows = {r["id"]:r for r in read(work/"inputs/index.json")["rows"]}
    labels = read(work/"inputs/holdout.json")
    result = {}
    evidence = {}
    for label in ("simp-commands","simp-methods"):
        data,_ = parse([work/(label+".log")])
        if set(data)!=set(ids):
            raise ValueError("Incomplete simplifier coverage")
        counts = Counter()
        for i,r in data.items():
            counts[r["status"]] += 1
            if r["status"]!="ok":
                continue
            original = set(labels[i]["next_names"])
            times = r["trials"]
            won = candidates(r,SUCCESS)
            counts["visible"] += bool(original & r["facts"].keys())
            counts["baseline_closed"] += local(r)
            counts["any_closed"] += bool(won)
            counts["extra_closed"] += bool(won and controls_failed(r))
            counts["named_extra_closed"] += bool(original & won and controls_failed(r))
            counts["has_timeout"] += any(v[0]=="timeout" for v in times.values())
        result[label]=dict(states=counts,elapsed=stats([r["total_us"] for r in data.values() if r["status"]=="ok"]))
        evidence[label]=data
    cases = []
    for i in ids:
        a,b=evidence["simp-commands"][i],evidence["simp-methods"][i]
        paired = a["status"]==b["status"]=="ok"
        winners = []
        if paired and controls_failed(a) and controls_failed(b):
            winners = [m for m,t in b["trials"].items() if ":" in m and t[0] in SUCCESS and
                       a["trials"].get(m,["missing"])[0] in SUCCESS]
        cases.append(dict(id=i,target=rows[i]["target"], paired=paired, wins=winners,
                         name_matches=labels[i]["next_names"],
                         ranks={op:b["facts"][op.split(":")[1]][0] for op in winners},
                         controls={k:[engine["trials"].get(m,[None])[0] for m in ("local","simp")]
                                   for k,engine in (("commands",a),("methods",b))}))
    result.update(cohort=len(ids),paired=sum(r["paired"] for r in cases),
                  confirmed_extra=sum(bool(r["wins"]) for r in cases), rows=cases)
    (out/"simplifier.json").write_text(json.dumps(result,indent=2,sort_keys=True)+"\n")
    print({k:v for k,v in result.items() if k!="rows"})


if __name__ == "__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("mode",choices=["select","score"])
    for name in ("run","work","out"):
        ap.add_argument(name,type=Path)
    args=ap.parse_args()
    if args.mode=="select":
        select(args.run,args.work)
    else:
        score(args.work,args.out)
