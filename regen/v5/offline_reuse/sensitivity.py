"""After the blind replay, remove explicit uses from the hard-intersection scripts.

These edits target the ten observed lines in this frozen sample. They are NOT
the shortlist strategy. The original and edited scripts are checked afresh.
"""
import argparse
from pathlib import Path
import json
from collections import Counter
from prepare import check, request, fp
from score import parse, read


# id -> (operation, literal fragment, replacement, names removed)
# None means to omit the entire one-method apply line.
EDITS = {
    13: ("subst", "subst beta_brun, ", "", ["beta_brun"]),
    18: ("simp", "add: alpha_ro_ret ", "", ["alpha_ro_ret"]),
    23: ("OF", "[OF main_kvm]", "", ["main_kvm"]),
    24: ("alternatives", "rule csku_bindE | ", "", ["csku_bindE"]),
    26: ("wpsimp", "wp: bkw_signal bkw_del ", "wp: bkw_del ", ["bkw_signal"]),
    41: ("wp", "wp bt_get_all bt_buf_cap bt_buf_mdb", "wp", ["bt_get_all","bt_buf_cap","bt_buf_mdb"]),
    47: ("unfold_rule", ",rule d121_abs_run", "", ["d121_abs_run"]),
    76: ("rule", None, "", ["main_down_le"]),
    80: ("simp", " delta_invocation_type)", ")", ["delta_invocation_type"]),
    82: ("frule", None, "", ["delta_pte_lookup"]),
}


def plan(run,work):
    groups = read(Path(__file__).resolve().parents[3]/"docs/pm-v5/reuse-audit/historical_groups.json")["groups"]
    h = read(work/"helper_index.json")
    data = parse([work/"helpers-methods.log"])[0]
    commands = parse([work/"helpers-commands.log"])[0]
    ids = {int(r["id"]) for r in h["rows"] if r["target"] in groups["both"] and
           h["labels"][r["id"]]["next_names"] and data[r["id"]]["status"]==commands[r["id"]]["status"]=="ok"}
    # Sample membership is frozen. A new timeout can censor a result but must never
    # allow a different script to stand in for it.
    check(ids <= set(EDITS), "Unexpected held-out case")
    q = {e["probe_id"]:e for e in map(json.loads,(run/"log/timeline.jsonl").read_bytes().splitlines())
         if e["event_type"]=="probe_queued"}
    root=work/"sensitivity"
    root.mkdir()
    rows={}
    for j,(op,fragment,replace,removed) in EDITS.items():
        r=h["rows"][j]
        key=r["id"]
        check(r["target"] in groups["both"] and set(removed)<=set(h["labels"][key]["next_names"]),
              "Unexpected hard sample")
        ctx,parts,body=request(run,q[r["probe"]])
        before=body[:r["pos"]]
        line,sep,after=body[r["pos"]:].partition("\n")
        check(fp([r["target"],ctx+chr(1).join(parts+[before])])==r["state_input"],"Changed prefix")
        if fragment is None:
            check(line.strip().startswith("apply (") and line.strip().endswith(")"),"Changed method")
            edited=""
        else:
            check(line.count(fragment)==1,"Changed use")
            edited=line.replace(fragment,replace)
        check(all(n not in edited for n in removed),"Use not removed")
        original = data[key]
        record = dict(id=key,probe=r["probe"],target=r["target"],operation=op,removed=removed,
                      in_paired_sample=j in ids, suffix_hash=fp(after),prefix_hash=r["state_input"],
                      trials={k:v[0:3] for k,v in original["trials"].items() if k.partition(":")[2] in removed})
        for arm,step in (("original",line),("omit",edited)):
            i=f"{len(rows):05d}"
            text=ctx+chr(1).join(parts+[before+step+sep+after])
            (root/(i+".input")).write_text(text)
            rows[i]=dict(record,arm=arm)
    (root/"index").write_text("\n".join(rows))
    (work/"sensitivity.json").write_text(json.dumps(rows,indent=2))
    print(len(rows),"scripts",flush=True)


def score(work,out):
    from confirm import validations
    rows=validations(work,"sensitivity")
    pairs={}
    reasons = {}
    for line in (work/"sensitivity.log").read_text(errors="replace").splitlines():
        if line.startswith("PM_REASON "):
            _,i,text = line.split(" ",2)
            categories = ("Failed to apply proof method","Failed to apply initial proof method",
                          "Failed to finish proof","Excessive subgoal parameter specification")
            reasons[i]=next((c for c in categories if text.startswith(c)),"other")
    for i,record in rows.items():
        arm=record.pop("arm")
        status=record.pop("result")
        t=record.pop("seconds")
        p=pairs.setdefault(record["id"],record)
        p[arm]=dict(status=status,seconds=t)
        if i in reasons:
            p[arm]["diagnostic"]=reasons[i]
    outcomes=Counter()
    targets=set()
    for r in pairs.values():
        a,b=r["original"]["status"],r["omit"]["status"]
        outcomes[a+"_"+b]+=1
        if a=="theory" and b=="error":
            targets.add(r["target"])
    result=dict(pairs=pairs,outcomes=outcomes,changed_targets=sorted(targets))
    (out/"sensitivity.json").write_text(json.dumps(result,indent=2,sort_keys=True)+"\n")
    print(outcomes,targets)


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("mode",choices=["select","score"])
    for arg in ("run","work","out"):
        cli.add_argument(arg,type=Path)
    args=cli.parse_args()
    if args.mode=="select":
        plan(args.run,args.work)
    else:
        score(args.work,args.out)
