"""Read the two independent native runs. Only this scorer reads the held-out labels."""
import argparse
from collections import Counter,defaultdict
import gzip
import json
import math
from pathlib import Path

SUCCESS = {"cheap","closed"}
CHANGED = SUCCESS | {"residual"}


def read(path):
    return json.loads(path.read_bytes())


def stats(us):
    v = sorted(us)
    if not v:
        return {"n": 0}
    return dict(n=len(v),total_s=round(sum(v)/1e6,4),p50_ms=v[math.ceil(.5*len(v))-1]/1000,
                p95_ms=v[math.ceil(.95*len(v))-1]/1000)


def parse(paths, complete=True):
    data = defaultdict(lambda: dict(facts={}, trials={}, cost={}))
    resident = []
    for path in paths:
        end = False
        last_skip = None
        for line in path.read_text(errors="replace").splitlines():
            if line.startswith("Timeout after ") and last_skip:
                data[last_skip]["status"]="skip_timeout"
                last_skip=None
            if not line.startswith("PM_"):
                continue
            k,*v = line.split()
            last_skip = None
            if k == "PM_END":
                end = True
                continue
            if k == "PM_READY":
                continue
            if k == "PM_MEMORY":
                resident.append(int(v[0]))
                continue
            if k not in ("PM_FIN","PM_MISS","PM_LOAD","PM_SKIP","PM_STATE","PM_FACT","PM_TRY","PM_RANK"):
                raise ValueError(k)
            r = data[v[0]]
            if k == "PM_STATE":
                r["goals"],r["size"],r["names"],r["visible"],r["rank_us"] = map(int,v[1:])
            if k == "PM_FACT":
                r["facts"][v[1]] = list(map(int,v[2:]))
            if k == "PM_TRY":
                if v[1] in r["trials"]:
                    raise ValueError("duplicate method in "+v[0])
                r["trials"][v[1]] = [v[2],*map(int,v[3:])]
            if k == "PM_RANK":
                r["cost"][int(v[1])] = int(v[2])
            if k in ("PM_LOAD","PM_MISS"):
                r["load_us"] = int(v[1])
            if k in ("PM_FIN","PM_SKIP","PM_MISS"):
                if "status" in r:
                    raise ValueError("duplicate terminal row")
                if k == "PM_FIN":
                    r.update(status="ok",total_us=int(v[1]))
                    if len(r["facts"]) != r["visible"] or len(r["cost"]) != r["visible"]:
                        raise ValueError("incomplete enumeration")
                else:
                    r["status"] = k[3:].lower()+"_"+v[-1]
                    if k == "PM_SKIP" and v[-1]=="exception":
                        last_skip = v[0]
        if complete and not end:
            raise ValueError("Incomplete native run "+str(path))
    return dict(data),resident


def factname(op):
    return op.partition(":")[-1]


def local(r):
    return any(r["trials"][k][0] in SUCCESS for k in ("local","simp"))


def controls_failed(r):
    return all(r["trials"].get(k,["missing"])[0] in {"failed","same","residual"} for k in ("local","simp"))


def candidates(r, states, methods=None):
    return {factname(m) for m,a in r["trials"].items()
            if ":" in m and a[0] in states and (methods is None or m.partition(":")[0] in methods)}


def rank(r, ns):
    return min((r["facts"][n][0] for n in ns if n in r["facts"]),default=999999)


def focus(xs, labels):
    counts = Counter()
    by_op = defaultdict(Counter)
    targets = defaultdict(set)
    topk = defaultdict(Counter)
    time_k = defaultdict(list)
    for row,r in xs:
        def add(k, cond=True):
            if cond:
                counts[k] += 1
                targets[k].add(row["target"])
        add("states")
        add("visible",r["visible"])
        add("no_visible",not r["visible"])
        add("local_solved",local(r))
        won = candidates(r,SUCCESS)
        moved = candidates(r,CHANGED)
        rewrite = candidates(r,CHANGED,{"sym","subst"})
        direct = candidates(r,CHANGED,{"rule"})
        add("candidate_solved",won)
        add("controls_unresolved",not local(r) and not controls_failed(r))
        add("additional_solved",won and controls_failed(r))
        add("rule_solved",candidates(r,SUCCESS,{"rule"}))
        add("rewrite_solved",candidates(r,SUCCESS,{"sym","subst"}))
        add("activity",moved)
        add("rewrite_activity",rewrite)
        add("rule_activity",direct)
        add("rewrite_only_activity",rewrite and not direct)
        add("residual_only",moved and not won)
        add("residual_expands",any(a[0]=="residual" and a[1]>1 for op,a in r["trials"].items() if ":" in op))
        add("has_timeout",any(a[0]=="timeout" for a in r["trials"].values()))
        add("missed_by_unify",won and not any(r["facts"][n][1] for n in won))
        for op,(code,n,sz,us) in r["trials"].items():
            by_op[op.split(":")[0]][code] += 1
        prior = set(row["prior_in_closure"])
        add("prior_find", prior)
        add("prior_find_resolved",prior & r["facts"].keys())
        add("prior_find_activity",prior & moved)
        add("prior_find_solved",prior & won)
        read_names = set(row["read_in_closure"])
        add("prior_read", read_names)
        add("prior_read_activity",read_names & moved)
        add("prior_read_solved",read_names & won)
        exact = set(row["read_exact_library_prefix"])
        add("prior_read_exact",exact)
        add("prior_read_exact_resolved",exact & r["facts"].keys())
        add("prior_read_exact_activity",exact & moved)
        add("prior_read_exact_solved",exact & won)
        label = labels.get(row["id"],{})
        named = set(label.get("next_names",[]))
        plain = label.get("plain")
        add("mentions",named)
        add("mentions_visible",named & r["facts"].keys())
        add("mentions_action",named & moved)
        add("mentions_solved",named & won)
        add("plain",plain)
        add("plain_action",plain and r["trials"].get(plain,[None])[0] in CHANGED)
        add("plain_solved",plain and r["trials"].get(plain,[None])[0] in SUCCESS)
        for k in (1,3,5,10):
            budget = topk[str(k)]
            for key,ns in [("solved",won),("additional",won if controls_failed(r) else set()),
                           ("any_step",moved),("rewrite",rewrite),("mentions",named),
                           ("plain", {factname(plain)} if plain else set())]:
                budget[key] += int(rank(r,ns) <= k)
            if r["visible"]:
                time_k[str(k)].append(r["cost"][min(k,r["visible"])])
    return dict(counts=counts,targets={key:len(ts) for key,ts in targets.items()},
                operations=by_op,top_k=topk,top_k_times_including_controls={k:stats(v) for k,v in time_k.items()},
                full_times_visible=stats([r["total_us"] for _,r in xs if r["visible"]]))


def compare(rows, engines, labels, groups):
    table = {}
    common = [row for row in rows if all(engine[row["id"]]["status"]=="ok" for engine in engines.values())]
    for name,data in engines.items():
        ok = [(r,data[r["id"]]) for r in rows if data[r["id"]]["status"]=="ok"]
        table[name] = dict(status=Counter(e["status"] for e in data.values()),
            prefix_replay=stats([e["load_us"] for e in data.values()]),
            assessment=stats([e["total_us"] for _,e in ok]),
            matched_assessment=stats([data[r["id"]]["total_us"] for r in common]),
            matched_top3=stats([data[r["id"]]["cost"][min(data[r["id"]]["visible"],3)]
                               for r in common if data[r["id"]]["visible"]]),
            sections={})
        for label,sub in [("all",ok),("partial",[(r,e) for r,e in ok if r["kind"]=="partial"]),
                          ("cut",[(r,e) for r,e in ok if r["kind"]=="cut"]),
                          ("high_probe",[(r,e) for r,e in ok if r["target"] in groups["high_probe"]]),
                          ("both",[(r,e) for r,e in ok if r["target"] in groups["both"]])]:
            table[name]["sections"][label] = focus(sub,labels)
    for name,data in engines.items():
        observed = [r for r in data.values() if r.get("visible",0) and min(r["visible"],3) in r["cost"]]
        table[name]["top3_including_interrupted"] = stats([r["cost"][min(r["visible"],3)] for r in observed])
        table[name]["top3_but_not_all"] = sum(r["status"]!="ok" for r in observed)
        table[name]["top3_over_100ms"] = sum(r["cost"][min(r["visible"],3)]>100000 for r in observed)
    pairs = Counter()
    differences = []
    for r in common:
        i = r["id"]
        a,b = engines["commands"][i],engines["methods"][i]
        pairs["states"]+=1
        if a["facts"] != b["facts"] or a["goals"] != b["goals"] or a["size"] != b["size"]:
            pairs["state_or_ranking_mismatch"]+=1
        for method in a["trials"].keys() | b["trials"].keys():
            x = a["trials"].get(method,["missing"])[:3]
            y = b["trials"].get(method,["missing"])[:3]
            pairs["trials"]+=1
            if ":" in method and y[0] in SUCCESS:
                pairs["all_paired_method_wins"]+=1
                if x[0]=="timeout":
                    pairs["command_timeout_on_win"]+=1
            if "timeout" in (x[0],y[0]):
                pairs["timeout_in_either"]+=1
                continue
            if x != y:
                pairs["non_timeout_diff"]+=1
                differences.append([i,method,x,y])
            if ":" in method:
                if y[0] in SUCCESS:
                    pairs["methods_closed"]+=1
                    pairs["closed_confirmed"]+=int(x[0] in SUCCESS)
                if method.startswith(("sym:","subst:")) and y[0] in CHANGED:
                    pairs["methods_rewrite_change"]+=1
                    pairs["rewrite_confirmed"]+=int(x==y)
    # Include even the observations on the fast path where commands timed out or could not replay.
    all_methods = Counter()
    for i,b in engines["methods"].items():
        if b["status"]!="ok":
            continue
        for method,y in b["trials"].items():
            if ":" not in method or y[0] not in SUCCESS:
                continue
            a=engines["commands"][i]
            reference=a["trials"].get(method,["missing"])
            all_methods["wins"]+=1
            all_methods[reference[0]]+=1
            if reference[0] in SUCCESS and controls_failed(a) and controls_failed(b):
                all_methods["extra_confirmed"]+=1
    return dict(engines=table, paired=pairs, all_methods_wins=all_methods,
                non_timeout_diff=sorted(differences))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("work",type=Path)
    cli.add_argument("out",type=Path)
    args=cli.parse_args()
    index = read(args.work/"inputs/index.json")
    rows = index["rows"]
    labels = read(args.work/"inputs/holdout.json")
    groups = read(Path(__file__).resolve().parents[3]/"docs/pm-v5/reuse-audit/historical_groups.json")["groups"]
    engines,peaks = {},{}
    for name,p in [("commands","result"),("methods","fast")]:
        engines[name],peaks[name] = parse(sorted(args.work.glob(p+"[0-9]*.log")))
        if set(engines[name]) != {r["id"] for r in rows}:
            raise ValueError("expected exactly one terminal state per sample")
    doc = compare(rows,engines,labels,groups)
    doc.update(input_stats=index["stats"], container_peaks=peaks)
    (args.out/"results.json").write_text(json.dumps(doc,sort_keys=True,indent=2)+"\n")
    # Only compact evidence and public names. No proof texts, commands, raw traces or user sessions.
    with (args.out/"trials.jsonl.gz").open("wb") as stream:
        with gzip.GzipFile(filename="",mode="wb",fileobj=stream,mtime=0) as g:
            for r in rows:
                obj = dict(**r,heldout=labels.get(r["id"]),**{n:v[r["id"]] for n,v in engines.items()})
                g.write((json.dumps(obj,sort_keys=True,separators=(",",":"))+"\n").encode())
    print(doc["paired"])


if __name__ == "__main__":
    main()
