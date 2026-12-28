"""Replay real find requests. Keep every original non-helper position and explicit query tier."""
import csv
from collections import defaultdict
import json
from pathlib import Path
import sys
from unittest.mock import patch

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/"reuse-20261226"))
import library
with patch.object(library,"save_csv",lambda *a,**kw:None):
    import library_recall as original
sys.path.insert(0,str(HERE))
from replay import visible_events, load
from rank import Index,inv
import re

POLICIES=("popular","TR","TRE")


def run():
    events,spec,_=load()
    idx=Index(spec)
    query={q["event_id"]:q for q in original.queries}
    pages=visible_events({e["thread_id"] for e in original.queries})
    page=next(pages,None)
    seen=defaultdict(set)
    lists={}
    for event in events:
        if event["event_type"]=="selection_committed":
            idx.accept(event)
            continue
        if event["event_type"]!="retrieved":
            continue
        e=query[event["event_id"]]
        tid=e["thread_id"]
        t,=e["target_ids"]
        pos=e["i"]
        while page and page[0]+inv.MS<e["utc_ns"]:
            time,thread,n,text=page
            for i in idx.by_name.get(n,()):
                p,_=idx.docs[i]
                h=idx.a.candidates[n][p][2]
                if (idx.a.published[p]+inv.MS<time and h in text and
                    re.search(r"(?<![\w'])"+re.escape(h)+r"(?=\s|$)",text)):
                    seen[thread].add(i)
            page=next(pages,None)
        # The repository signal is evaluated before using this request's hits.
        ranks,_=idx.rank(t,set(),seen[tid],[],set())
        q=original.terms(original.query_text[e["query_hash"]])
        words=q | original.terms(spec[t]["statement"])
        rows=[(c,original.score(c,words),original.score(c,q)) for c in original.pool(pos,t)]
        assert idx.known=={p for p,i in original.pub.items() if i<pos}
        rows=[r for r in rows if r[1]]
        rows.sort(key=lambda r:(-r[2],-r[1],r[0].state!="selected",r[0].p))
        base=rows[:6]
        assert len(base)==6
        candidates=[r for r in rows if r[0].state=="selected" and (r[0].p,r[0].n) in idx.address]
        def key(r):
            return r[0].p,r[0].n,r[0].state
        lists[pos]={"K0":list(map(key,base))}
        for policy in POLICIES:
            rank={idx.docs[i]:v for v,i in enumerate(ranks.get(policy,()))}
            # Same six slots, same explicit-query score at each position.
            order=sorted(candidates,key=lambda r:(-r[2],rank.get((r[0].p,r[0].n),999)))
            chosen=iter(order)
            slate=[]
            for x in base:
                y=next(chosen) if x in candidates else x
                assert y[2]==x[2]
                slate.append(key(y))
            # Frozen draft/spec slots can already be repeated. Never introduce
            # another duplicate by changing the accepted helper order.
            assert len(slate)==6 and len(set(slate))>=len(set(lists[pos]["K0"])), (pos,base,slate)
            lists[pos][policy]=slate
    assert len(lists)==355
    return lists


def evaluate(lists):
    with (HERE.parent/"substitution/reference-paths.csv").open() as f:
        labels={(r["target"],r["provider"],r["name"]) for r in csv.DictReader(f)}
    valid={e["i"]:e["target_ids"][0] for e in original.queries
           if (job:=original.submitted[e["target_ids"][0]])["i"]>e["i"] and job["thread_id"]==e["thread_id"]}
    gold={k for k in labels if any(k[0]==t and original.pub[k[1]]<i for i,t in valid.items())}
    assert len(valid)==343 and len(gold)==815
    timing(lists,valid,gold)
    groups=json.loads((HERE.parent/"reuse-audit/historical_groups.json").read_bytes())["groups"]
    out={}
    changes=[]
    for policy in ("K0",*POLICIES):
        hit={(t,p,n) for i,t in valid.items() for p,n,state in lists[i][policy] if state=="selected"} & gold
        if policy=="K0":
            base=hit
            assert len(base)==74
        for t,p,n in sorted(hit ^ base):
            changes.append(dict(policy=policy,target=t,provider=p,name=n,change="gain" if (t,p,n) in hit else "loss"))
        stats={"changed_requests":sum(lists[i][policy]!=lists[i]["K0"] for i in valid)}
        for group,targets in [("all",set(valid.values())),("high",set(groups["high_probe"])),("core",set(groups["both"]))]:
            subset={k for k in gold if k[0] in targets}
            stats[group]=dict(gold=len(subset),hits=len(hit&subset),targets=len({k[0] for k in hit&subset}),
                              gains=len((hit-base)&subset),losses=len((base-hit)&subset))
        out[policy]=stats
    with (HERE/"query_changes.csv").open("w",newline="") as f:
        writer=csv.DictWriter(f,["policy","target","provider","name","change"],lineterminator="\n")
        writer.writeheader()
        writer.writerows(changes)
    (HERE/"queries.json").write_text(json.dumps(out,indent=2)+"\n")
    print(out)


def timing(lists,valid,gold):
    # A lookup can also follow the first use. Isolate predictions made before
    # an observable first call, excluding names already in handwritten drafts.
    with (HERE.parent/"substitution/reference-paths.csv").open() as f:
        first={(x["target"],x["provider"],x["name"]):x["first_probe"] for x in csv.DictReader(f)}
    events,spec,_=load()
    order={e["probe_id"]:e["utc_ns"] for e in events if e["event_type"]=="probe_queued"}
    ids={q["event_id"]:q["i"] for q in original.queries}
    seen=defaultdict(set)
    names=defaultdict(set)
    for t,p,n in gold:
        names[t].add(n)
    statements={t:s["statement"] for t,s in spec.items()}
    opportunities=defaultdict(set)
    hits=defaultdict(set)
    for e in events:
        if e["event_type"]=="probe_queued" and e["probe_purpose"] in ("proof","helper"):
            t=e["logical_target"]
            if t in names and e["thread_id"]==original.submitted[t]["thread_id"]:
                parts,body=inv.ci.read_request(e)
                manual=inv.ci.manual_prefix(e,parts,original.sel,statements)
                seen[t].update(set(inv.ci.ab.WORD.findall("\n".join([*manual,body]))) & names[t])
        if e["event_type"]!="retrieved" or ids[e["event_id"]] not in valid:
            continue
        i=ids[e["event_id"]]
        t=valid[i]
        words=set(inv.ci.ab.WORD.findall(original.query_text[e["query_hash"]]))
        for key in gold:
            u,p,n=key
            if u!=t or original.pub[p]>=i:
                continue
            when=first[key]
            if not when or order[when]<=e["utc_ns"]:
                continue
            for label in ["before_first"]+([] if n in words or n in seen[t] else ["before_name"]):
                opportunities[label].add(key)
                for policy,items in lists[i].items():
                    if (p,n,"selected") in items:
                        hits[label,policy].add(key)
    groups=json.loads((HERE.parent/"reuse-audit/historical_groups.json").read_bytes())["groups"]
    rows=[]
    for label,keys in opportunities.items():
        for group,ts in [("all",set(valid.values())),("high",set(groups["high_probe"])),("core",set(groups["both"]))]:
            pool={k for k in keys if k[0] in ts}
            for policy in ("K0",*POLICIES):
                found=hits[label,policy] & pool
                rows.append(dict(label=label,group=group,policy=policy,gold=len(pool),hits=len(found),
                                 targets=len({t for t,p,n in found}),gains=len(found-hits[label,"K0"]),
                                 losses=len((hits[label,"K0"] & pool)-found)))
    with (HERE/"query-timing.csv").open("w",newline="") as f:
        writer=csv.DictWriter(f,list(rows[0]),lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__=="__main__":
    evaluate(run())
