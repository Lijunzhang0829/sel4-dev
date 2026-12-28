"""Validation only. Replace one held-out line, freeze all later commands verbatim."""
import argparse
import json
from pathlib import Path
from prepare import check, request, fp
from score import parse, read, controls_failed, SUCCESS


def generate(run,work):
    index = read(work/"inputs/index.json")
    q = {e["probe_id"]:e for e in map(json.loads,(run/"log/timeline.jsonl").read_bytes().splitlines())
         if e["event_type"]=="probe_queued"}
    # Both source passes must have completed. The second engine separately confirms the same wins.
    main = parse(sorted(work.glob("fast[01].log")))[0]
    rewrite = parse([work/"simp-commands.log"])[0]
    folder = work/"confirm"
    folder.mkdir()
    plan={}
    spec = {"rule":"rule {}", "sym":"rule {}[symmetric]", "subst":"subst {}",
            "only":"simp only: {}", "add":"simp add: {}"}
    for source,group in [("main",main),("rewrite",rewrite)]:
        for k,obs in sorted(group.items()):
            if obs["status"]!="ok" or not controls_failed(obs):
                continue
            wins = {op:val for op,val in obs["trials"].items() if ":" in op and val[0] in SUCCESS}
            row = index["rows"][int(k)]
            if not wins or row["kind"]!="cut":
                continue
            e = q[row["probe"]]
            ctx,parts,body = request(run,e)
            head = body[:row["pos"]]
            a,sep,rest = body[row["pos"]:].partition("\n")
            check(fp([row["target"],ctx+chr(1).join(parts+[head])])==row["state_input"],"prefix mismatch")
            close = "\ndone" if a.lstrip().startswith("by ") else ""
            variants = {"original":a, "local":"apply (assumption | rule refl | simp)"+close}
            for action,(status,n,_,_) in wins.items():
                method,name=action.split(":")
                step="apply ("+spec[method].format(name)+")"
                if status=="cheap":
                    step += "\napply (assumption | rule refl)" * n
                variants[action] = step+close
            for label,line in variants.items():
                uid=str(len(plan)).zfill(5)
                text=ctx+chr(1).join(parts+[head+line+sep+rest])
                (folder/(uid+".input")).write_text(text)
                plan[uid]=dict(source=source,id=k,target=row["target"],probe=row["probe"],
                               action=label,identical=line.strip()==a.strip(),suffix_hash=fp(rest))
    (folder/"index").write_text("\n".join(plan))
    (work/"confirm.json").write_text(json.dumps(plan,indent=2))
    print(len(plan),"validation scripts")


def validations(work,name):
    data=read(work/(name+".json"))
    lines=(work/(name+".log")).read_text(errors="replace").splitlines()
    check("PM_END" in lines,"interrupted validation")
    for line in lines:
        if line.startswith("PM_VALIDATE "):
            _,uid,result,t=line.split()
            check(uid in data and "result" not in data[uid],"unknown or duplicated validation row")
            check(result in {"theory","proof","other","error","timeout"},"invalid validation status")
            data[uid].update(result=result,seconds=float(t))
    check(all("result" in v for v in data.values()),"incomplete validation")
    return data


def summarize(work,out):
    data=validations(work,"confirm")
    (out/"continuations.json").write_text(json.dumps(data,indent=2,sort_keys=True)+"\n")
    print([(r["target"],r["action"],r["result"]) for r in data.values()])


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("mode",choices=["generate","score"])
    for k in ("run","work","out"):
        ap.add_argument(k,type=Path)
    args=ap.parse_args()
    if args.mode=="generate":
        generate(args.run,args.work)
    else:
        summarize(args.work,args.out)
