"""Separate sample of raw helper probes from the previously frozen difficult cohort."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
from prepare import DECL, CUT, FORBID, fp, request
from score import read, compare, parse

GROUPS = Path(__file__).resolve().parents[3]/"docs/pm-v5/reuse-audit/historical_groups.json"


def select(run,work):
    groups = read(GROUPS)["groups"]
    targets = set(groups["high_probe"])
    q, opts, seen = {}, defaultdict(list), set()
    stats=Counter()
    for e in map(json.loads,(run/"log/timeline.jsonl").read_bytes().splitlines()):
        if e["event_type"]=="probe_queued":
            q[e["probe_id"]] = e
        if (e["event_type"] != "probe_finished" or e["logical_target"] not in targets or
            e["probe_purpose"]!="helper" or e["status"]!="finished"):
            continue
        stats["completed_helpers"]+=1
        t=e["logical_target"]
        req=q[e["probe_id"]]
        raw = (run/"work/state"/req["lane"]/req["probe_id"]/"input").read_bytes()
        if FORBID.search(raw[34:].decode()):
            stats["excluded_syntax"]+=1
            continue
        ctx,parts,body=request(run,req)
        possible=[]
        for m in CUT.finditer(body):
            prefix=body[:m.start()]
            # Exclude the most recent declaration, even if Isabelle might already have proved it.
            heads = list(DECL.finditer(prefix))
            prior=prefix[:heads[-1].start()] if heads else ""
            names=sorted(set(DECL.findall("\n".join([*parts,prior]))))
            if not names:
                continue
            text=ctx+chr(1).join(parts+[prefix])
            key=fp([t,text])
            if key in seen:
                continue
            seen.add(key)
            possible.append((key,m.start(),text,names))
        if not possible:
            continue
        # One prefix per request by deterministic hash, with no next-operation preference.
        key,pos,text,names=min(possible)
        opts[t].append((key,pos,text,names,req["probe_id"],body))
        stats["eligible_requests"]+=1
    out=work/"helpers"
    out.mkdir()
    rows=[];labels={}
    for t in sorted(opts):
        # Four uniformly hash-ordered, distinct probe requests at most per target.
        for key,pos,text,names,rid,body in sorted(opts[t],key=lambda r:fp(r[4]))[:4]:
            i=f"{len(rows):05d}"
            (out/(i+".input")).write_text(text)
            (out/(i+".names")).write_text("\n".join(names))
            rows.append(dict(id=i,target=t,kind="helper",state_input=key,probe=rid,pos=pos,declared=len(names),
                             prior_in_closure=[],read_in_closure=[],read_exact_library_prefix=[]))
            line=body[pos:].splitlines()[0]
            labels[i]=dict(next_names=sorted(set(re.findall(r"[A-Za-z][A-Za-z0-9_']*",line)).intersection(names)))
    (out/"index").write_text("\n".join(r["id"] for r in rows))
    doc=dict(stats=stats,rows=rows,labels=labels,missing=sorted(targets-opts.keys()))
    (work/"helper_index.json").write_text(json.dumps(doc,indent=2))
    print(stats,len(rows),len(opts),len(opts.keys() & set(groups["both"])),doc["missing"])


def score(work,out):
    index=read(work/"helper_index.json")
    groups=read(GROUPS)["groups"]
    rows=index["rows"]
    engines={k:parse([work/("helpers-"+k+".log")])[0] for k in ("methods","commands")}
    doc=compare(rows,engines,index["labels"],groups)
    doc.update(index)
    for r in rows:
        r["scores"]={}
        for k,data in engines.items():
            x=data[r["id"]]
            r["scores"][k]=dict(status=x["status"],elapsed_us=x.get("total_us"),
                       local=[x["trials"].get(op,[None])[0] for op in ("local","simp")],
                       successes=[op for op,v in x["trials"].items() if ":" in op and v[0] in ("closed","cheap")])
    (out/"hard_helpers.json").write_text(json.dumps(doc,sort_keys=True,indent=2)+"\n")
    print(doc["paired"],doc["engines"]["methods"]["sections"]["all"]["counts"])


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("mode",choices=["select","score"])
    for item in ("run","work","out"):
        cli.add_argument(item,type=Path)
    args=cli.parse_args()
    if args.mode=="select":
        select(args.run,args.work)
    else:
        score(args.work,args.out)
