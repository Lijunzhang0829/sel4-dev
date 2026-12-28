"""Post-hoc headroom analysis. Keep timing, offline decisions and provenance separate."""
import argparse
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path
from prepare import DECL, check, fp, request
from score import CHANGED, SUCCESS, controls_failed, read, parse, stats


def shortlist(facts, strategy, obtains):
    order = sorted(facts,key=lambda name:facts[name][0])
    if strategy=="full":
        return order
    if strategy=="direct_only":
        order = [n for n in order if facts[n][1]]
    elif strategy=="skip_obtains":
        order = [n for n in order if n not in obtains]
    elif strategy=="overlap":
        order = sorted(order,key=lambda n:(-facts[n][2],facts[n][3],n))
    elif strategy!="original":
        raise ValueError(strategy)
    return order[:3]


def assess(cases):
    table = {}
    for strategy in ("full","original","direct_only","skip_obtains","overlap"):
        t = Counter()
        elapsed = []
        for r,d in cases:
            facts = d["facts"]
            names = shortlist(facts,strategy,set(r["obtains"]))
            mentioned = set((r.get("heldout") or {}).get("next_names",[]))
            t["mentions"] += bool(mentioned & set(names))
            plain = (r.get("heldout") or {}).get("plain")
            t["plain"] += bool(plain and plain.split(":")[1] in names)
            trials = {k:v for k,v in d["trials"].items() if ":" in k and k.split(":")[1] in names}
            t["candidates"] += len(names)
            t["states"] += 1
            t["states_with_actions"] += bool(names)
            t["calls"] += len(trials)
            t["timeouts"] += sum(v[0]=="timeout" for v in trials.values())
            won = any(v[0] in SUCCESS for v in trials.values())
            t["solved"] += won
            t["additional"] += won and controls_failed(d)
            t["changed"] += any(v[0] in CHANGED for v in trials.values())
            t["residual_expanded"] += any(v[0]=="residual" and v[1]>1 for v in trials.values())
            elapsed.append(sum(v[-1] for v in trials.values()))
        table[strategy] = dict(t,trial_time_only=stats(elapsed))
    return table


def sources(run, all_rows, valid):
    # Reconstruct the exact order of --dep (including transitive library segments)
    # from the frozen client. Later segments may be --aux, --library or --prefix.
    wants = defaultdict(list)
    for z in valid.values():
        if ":" in z["action"]:
            wants[z["probe"]].append(z)
    benchmark = {c["id"]:c["statement"] for c in read(run/"task/benchmark.json")["contracts"]}
    selected,manifest,seen = {},{},set()
    events = sorted(map(json.loads,(run/"log/timeline.jsonl").read_bytes().splitlines()),key=lambda e:e["utc_ns"])
    result=[]
    for e in events:
        if e["event_type"]=="selection_committed":
            path=run/"work/state/refine/runs"/e["native_run_id"]/"manifest.json"
            inputs=read(path)["inputs"]
            for t in e["added"]:
                x=inputs[t]
                check(e["versions"][t]==fp(x),"Published entry mismatch")
                selected[t]=x
                for lib in x.get("libraries",[]):
                    manifest[fp(lib["aux"]+"\n")]="Library_"+fp(lib)
        if e["event_type"]!="probe_queued" or e["probe_id"] not in wants:
            continue
        _,parts,_=request(run,e)
        segments, included = [], set()
        for t in e["closure"]:
            x=selected[t]
            for lib in x.get("libraries",[]):
                code=fp(lib)
                if code not in included:
                    included.add(code)
                    segments.append(("library","Library_"+code,lib["aux"]+"\n"))
            segments.append(("provider",t,x["aux"]+"\n"+benchmark[t]+"\n"+x["proof"]+"\n"))
        check([x[-1] for x in segments]==parts[:len(segments)],"Published prefix mismatch")
        for p in parts[len(segments):]:
            matched=manifest.get(fp(p))
            segments.append(("extra_library_match" if matched else "extra",matched,p))
        for z in wants[e["probe_id"]]:
            i=z["id"]
            action=z["action"]
            name=action.split(":")[1]
            row=all_rows[i]
            seen.add((i,action))
            hits=[dict(segment=j,kind=k,provider=t,hash=fp(p)) for j,(k,t,p) in enumerate(segments)
                  if name in DECL.findall(p)]
            facts=row["methods"]["facts"]
            check(name in facts and hits,"Missing declaration")
            earlier_find=name in row["prior_in_closure"]
            earlier_read=name in row["read_exact_library_prefix"]
            result.append(dict(id=i,probe=z["probe"],target=z["target"],action=action,source=z["source"],
                segments=hits,earlier_find=earlier_find,earlier_read=earlier_read,
                next_line=name in row["heldout"]["next_names"],rank=facts[name][0],
                could_unify=bool(facts[name][1]),identical=z["identical"],result=z["result"]))
    check(len(seen)==sum(map(len,wants.values())),"Missing validation case")
    return result


def run_analysis(run,work,out):
    with gzip.open(out/"trials.jsonl.gz","rt") as stream:
        rows = {r["id"]:r for r in map(json.loads,stream)}
    valid=read(out/"continuations.json")
    main=[(r,r["methods"]) for r in rows.values() if r["methods"]["status"]=="ok" and r["methods"]["visible"]]
    simpl=parse([work/"simp-methods.log"])[0]
    rewrite=[(rows[i],x) for i,x in simpl.items() if x["status"]=="ok" and x["visible"]]
    doc = dict(main=assess(main), rewrite=assess(rewrite),sources=sources(run,rows,valid))
    (out/"shortlist.json").write_text(json.dumps(doc,sort_keys=True,indent=2)+"\n")
    for title in ("main","rewrite"):
        for s,x in doc[title].items():
            print(title,s,x["states"],x["calls"],x["additional"],x["plain"],x["mentions"],
                  x["trial_time_only"]["total_s"],x["residual_expanded"])
    for r in doc["sources"]:
        print(r["id"],r["action"],[(x["kind"],x["provider"]) for x in r["segments"]])


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    for key in ("run","work","out"):
        cli.add_argument(key,type=Path)
    args=cli.parse_args()
    run_analysis(args.run,args.work,args.out)
