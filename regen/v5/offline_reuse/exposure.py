"""Simplification after a real prior retrieval, plus a separate hard-helper cohort."""
import argparse
import json
import shutil
from pathlib import Path
from collections import Counter
from score import read, parse, stats, controls_failed, local, candidates, SUCCESS, CHANGED


def select(work):
    dest = work / "exposed"
    dest.mkdir()
    ids = []
    for row in read(work / "inputs/index.json")["rows"]:
        if row["kind"] != "partial":
            continue
        names = set(row["prior_in_closure"]) | set(row["read_exact_library_prefix"])
        if not names:
            continue
        key = row["id"]
        src = work / "inputs" / str(row["lane"])
        names &= set((src / (key + ".names")).read_text().splitlines())
        if not names:
            continue
        ids.append(key)
        shutil.copyfile(src / (key + ".input"), dest / (key + ".input"))
        (dest / (key + ".names")).write_text("\n".join(sorted(names)))
    (dest / "index").write_text("\n".join(ids))
    print(len(ids), "historical partials with declared candidates from prior exposure", flush=True)

def score(work,out):
    groups = read(Path(__file__).resolve().parents[3]/"docs/pm-v5/reuse-audit/historical_groups.json")["groups"]
    result = {}
    for experiment,folder,key in [("exposed","exposed","inputs/index.json"),
                                  ("retry","retry","inputs/index.json"),
                                  ("rewrite-helper","helpers","helper_index.json")]:
        ids = (work / folder / "index").read_text().splitlines()
        index = {row["id"]:row for row in read(work/key)["rows"]}
        data = {k:parse([work/(experiment+"-"+k+".log")])[0] for k in ["commands","methods"]}
        if any(set(d) != set(ids) for d in data.values()):
            raise ValueError("Incomplete rewrite replay")
        cases = []
        totals = {}
        elapsed = {}
        for i in ids:
            r = index[i]
            known = set((work/folder/(i+".names")).read_text().splitlines())
            pools = {"all":known}
            if r["target"] in groups["high_probe"]:
                pools["high_probe"] = known
            if r["target"] in groups["both"]:
                pools["both"] = known
            if experiment in {"exposed","retry"}:
                pools["prior_find"] = known & set(r["prior_in_closure"])
                pools["prior_read_exact"] = known & set(r["read_exact_library_prefix"])
            pair = {k:d[i] for k,d in data.items()}
            item = dict(id=i, target=r["target"], probe=r["probe"],
                        status={k:v["status"] for k,v in pair.items()}, groups={})
            cases.append(item)
            for label,ns in pools.items():
                if not ns:
                    continue
                t = totals.setdefault(label,Counter())
                t["included"] += 1
                item["groups"][label] = {"available":len(ns)}
                if any(v["status"]!="ok" for v in pair.values()):
                    continue
                a,b = pair["commands"],pair["methods"]
                t["paired"] += 1
                visible = ns & a["facts"].keys() & b["facts"].keys()
                t["resolved"] += bool(visible)
                t["eligible"] += bool(visible and controls_failed(a) and controls_failed(b))
                t["facts"] += len(visible)
                t["local_both"] += local(a) and local(b)
                t["both_controls_fail"] += controls_failed(a) and controls_failed(b)
                wins = []
                for name in sorted(visible):
                    for prefix in ("add:","only:"):
                        op = prefix+name
                        x,y = a["trials"][op][:3], b["trials"][op][:3]
                        t["trials"] += 1
                        if "timeout" in (x[0],y[0]):
                            t["timeout_either"] += 1
                        elif x != y:
                            t["non_timeout_diff"] += 1
                        elif x[0] in SUCCESS:
                            wins.append(op)
                extra = bool(wins and controls_failed(a) and controls_failed(b))
                t["any_closed"] += bool(wins)
                t["additional"] += extra
                t["changed"] += bool(visible & candidates(a,CHANGED) & candidates(b,CHANGED))
                item["groups"][label].update(resolved=len(visible),wins=wins,additional=extra)
        for k,d in data.items():
            elapsed[k] = dict(status=Counter(x["status"] for x in d.values()),
                              cost=stats([x["total_us"] for x in d.values() if x["status"]=="ok"]))
        counts = {}
        for label,t in totals.items():
            z = [p for p in cases if label in p["groups"]]
            t["targets"] = len({p["target"] for p in z})
            t["paired_targets"] = len({p["target"] for p in z if "wins" in p["groups"][label]})
            counts[label] = dict(t)
        result[experiment] = dict(summary=counts,engines=elapsed,cases=cases)
        print(experiment,counts)
    if {r["id"] for r in result["exposed"]["cases"] if any(
            status.startswith("miss_") for status in r["status"].values())} != {
            r["id"] for r in result["retry"]["cases"]}:
        raise ValueError("Retry set mismatch")
    (out/"rewrite_replay.json").write_text(json.dumps(result,sort_keys=True,indent=2)+"\n")


if __name__=="__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("mode",choices=["select","score"])
    cli.add_argument("work",type=Path)
    cli.add_argument("out",type=Path)
    args = cli.parse_args()
    if args.mode == "select":
        select(args.work)
    else:
        score(args.work,args.out)
