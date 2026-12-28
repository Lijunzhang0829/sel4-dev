"""Exploratory rule motivated by c0121. At most one hint per exact goal symbol."""
from collections import Counter
from contextlib import closing
import csv
import json
import re
import base_prediction as base

HERE = base.HERE


def main():
    env=base.archive_key(base.STAGE)
    root=base.ROOT/"reports/pm-foundation"/env
    assert base.prepare_facts.verified(root,env)
    with closing(base.foundation.connect(root/"base.sqlite",env)) as db:
        aliases=dict(db.execute("SELECT name,entry FROM aliases WHERE kind='fact'"))
        names=dict(db.execute("SELECT id,canonical FROM entries WHERE kind='fact'"))
    spec={v["id"]:v["statement"] for v in json.loads((base.STAGE/"task/benchmark.json").read_bytes())["contracts"]}
    groups=json.loads((HERE.parent/"reuse-audit/historical_groups.json").read_bytes())["groups"]
    def known(text):
        return {aliases[n] for n in base.WORD.findall(text) if n in aliases}
    # Generate and freeze recommendations without reading future labels.
    proposals={}
    for stream in base.streams():
        t=stream[0][1]["logical_target"]
        seen=known(spec[t])
        for _,e in stream:
            raw=base.read_input(e)
            seen.update(known(raw))
            seen.update(known((base.STAGE/"work"/e["diagnostic"]).read_text()))
            if e["probe_purpose"] not in ("proof","helper") or e["status"] not in ("error","partial"):
                continue
            feedback=base.extract(e,raw.split("\1")[-1])
            def suggest(text):
                hints=[]
                for n in base.WORD.findall(re.sub(r"\\<[^>]+>", " ", text)):
                    if len(n)<3:
                        continue
                    i=aliases.get(n+"_def")
                    if i and i not in seen and not names[i].startswith("HOL.") and names[i] not in hints:
                        hints.append(names[i])
                return hints[:4]
            proposals[e["probe_id"]]=(suggest(feedback["goal"]),suggest(spec[t]))
    assert len(proposals)==3260
    # Same adjacency / overlap and new-name labels as base_prediction.py.
    with (HERE/"base_pairs.csv").open() as f:
        gold={r["probe"]:set(r["fresh"].split("|")) for r in csv.DictReader(f) if r["label"]=="reference"}
    rows=[]
    for stream in base.streams():
        last=0
        for (_,e),(start,nxt) in zip(stream,stream[1:]):
            last=max(last,e["monotonic_ns"])
            pid=e["probe_id"]
            if pid not in proposals or last>e["monotonic_ns"] or last>=start or nxt["probe_purpose"] not in ("proof","helper"):
                continue
            t=e["logical_target"]
            hints,baseline=proposals[pid]
            matches=gold.get(pid,set()) & set(hints)
            rows.append(dict(probe=pid,target=t,high=int(t in groups["high_probe"]),core=int(t in groups["both"]),
                             next=nxt["probe_id"],status=nxt["status"],has_new=int(pid in gold),hints="|".join(hints),
                             matches="|".join(sorted(matches)),baseline="|".join(baseline),
                             baseline_matches="|".join(sorted(gold.get(pid,set()) & set(baseline)))))
    assert len(rows)==2838 and sum(r["has_new"] for r in rows)==636
    with (HERE/"definition-hints.csv").open("w",newline="") as f:
        w=csv.DictWriter(f,list(rows[0]),lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    results=[]
    for g in ("all","high","core"):
        cases=[r for r in rows if g=="all" or r[g]]
        for k in (1,4):
            for policy,col,mark in (("target","baseline","baseline_matches"),("goal","hints","matches")):
                exposed=[r for r in cases if r[col]]
                hits=[r for r in exposed if set(r[col].split("|")[:k]) & set(r[mark].split("|"))]
                rec=dict(group=g,k=k,policy=policy,cases=len(cases),positive=sum(r["has_new"] for r in cases),
                         exposed=len(exposed),slots=sum(len(r[col].split("|")[:k]) for r in exposed),
                         hit_pairs=len(hits),hit_targets=len({r["target"] for r in hits}),
                         status=Counter(r["status"] for r in hits))
                print(g,k,policy,rec["positive"],len(exposed),rec["slots"],len(hits),rec["hit_targets"],rec["status"])
                results.append(rec)
    (HERE/"definitions.json").write_text(json.dumps(results,indent=2)+"\n")

if __name__=="__main__":
    main()
