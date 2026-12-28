"""Score fixed recommendation lists against later drafts and accepted explicit uses."""
from collections import Counter,defaultdict
import csv
import gzip
import hashlib
import json

from replay import HERE, REFS, inv, load

POLICIES = ("recent","find","T","TR","TL","TG","TC","TGC","TLGC","TLGCR","TLGCRE",
            "popular","TE","TRE","TRG","TLGCE")


def read_csv(p):
    with p.open() as f:
        return list(csv.DictReader(f))


def write(name, rows):
    with (HERE/name).open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]),lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def inside(bits,i):
    return bool(bits & (1<<i))


def data():
    record=json.loads((HERE/"stream.json").read_bytes())
    blob=gzip.decompress((HERE/"rankings.jsonl.gz").read_bytes())
    assert hashlib.sha256(blob).hexdigest()==record["ranking_sha256"]
    records=list(map(json.loads,blob.splitlines()))
    cats=read_csv(HERE/"catalog.csv")
    index={(r["provider"],r["name"]):int(r["id"]) for r in cats}
    cohort,sel,contents,scopes,attached,submit,pub,_=inv.ci.read()
    assert len(cats)==len(index)==2897
    for i,c in enumerate(cats):
        p=c["provider"]
        assert i==int(c["id"]) and int(c["published"])==pub[p] and c["version"]==inv.prior.version(p,contents)
    events,spec,digest=load()
    assert digest==record["timeline"]
    by_target=defaultdict(list)
    by_pid={}
    done={}
    for e in events:
        k=e["event_type"]
        if k not in ("probe_queued","probe_finished") or e["probe_purpose"] not in ("proof","helper"):
            continue
        pid=e["probe_id"]
        if k=="probe_finished":
            done[pid]=e
        else:
            by_pid[pid]=e
            by_target[e["thread_id"],e["logical_target"]].append(pid)
    after={}
    for v in by_target.values():
        for j,pid in enumerate(v):
            after[pid]=v[j+1:j+4]
    labels=defaultdict(dict)
    for row in read_csv(REFS):
        t,p,n=row["target"],row["provider"],row["name"]
        i=index[p,n]
        assert i not in labels[t] and p in scopes[t]
        first=row["first_probe"]
        if first:
            ev=by_pid[first]
            assert ev["logical_target"]==t and ev["thread_id"]==submit[t]["thread_id"]
        labels[t][i]=row
    assert sum(map(len,labels.values()))==1550
    for r in records:
        for field in ("pool","shown"):
            r[field]=int.from_bytes(bytes.fromhex(r[field]),"little")
        for values in r["ranks"].values():
            assert len(set(values))==len(values)<=8
            for i in values:
                p=cats[i]["provider"]
                assert inside(r["pool"],i) and r["stamp"]>pub[p] and p!=r["target"] and r["target"] not in scopes[p]
    return records,cats,index,cohort,labels,by_pid,done,after,submit,sel,attached,spec


def direct_calls(e,sel,attached,statements,index):
    """A stricter alternate label not restricted to eventually accepted references."""
    parts,body=inv.ci.read_request(e)
    manual=inv.ci.manual_prefix(e,parts,sel,statements)
    local=set()
    for segment in [*manual,body]:
        code=inv.ci.mask_syntax(segment)[0]
        local.update(inv.ci.DECL.findall(code))
        local.update(inv.ci._ASSUMPTION.findall(code))
    scope=set(e["closure"]).union(*(attached[p] for p in e["closure"]))
    if not scope:
        return {}
    possible=set(inv.ci.ab.WORD.findall(body))-local
    candidates=defaultdict(list)
    for (p,n),i in index.items():
        if p in scope and n in possible:
            candidates[n].append(i)
    if not candidates:
        return {}
    calls={}
    for qualifier,n,offset,_ in inv.ci.references(body,set(candidates)):
        if not qualifier and len(candidates[n])==1:
            calls.setdefault(candidates[n][0],body.count("\n",0,offset)+1)
    return calls


def collect():
    records,cats,index,cohort,labels,by_pid,done,after,submit,sel,attached,spec=data()
    statements={k:s["statement"] for k,s in spec.items()}
    diagnostics={r["probe"]:r for r in records if r["stage"] not in ("start","open")}
    groups=cohort["groups"]
    examples=defaultdict(list)
    detail=[]
    exclusions=Counter()
    trials=[]
    seen=set()
    for r in records:
        pid,t,tid=r["probe"],r["target"],r["thread"]
        ns=r["stamp"]
        first=r["stage"] in ("start","open")
        authorship=submit[t]["thread_id"]==tid and submit[t]["utc_ns"]>ns
        r["high"]=int(t in groups["high_probe"])
        r["core"]=int(t in groups["both"])
        r["worker"]=int(r["actor"]!="main")
        available={i:ref for i,ref in labels[t].items() if inside(r["pool"],i)}
        if first:
            if authorship:
                examples[r["stage"]].append((r,set(available)))
                examples[r["stage"]+"_new"].append((r,{i for i in available if not inside(r["shown"],i)}))
            continue
        if r["stage"]=="prefix_error" or r["timeout"]:
            exclusions["prefix_or_timeout"]+=1
            continue
        if authorship and t not in seen:
            seen.add(t)
            examples["once"].append((r,set(available)))
        if not after[pid] or by_pid[after[pid][0]]["utc_ns"]<=ns:
            exclusions["no_adjacent"]+=1
            continue
        nxt=after[pid][0]
        next_event=by_pid[nxt]
        delay=(next_event["utc_ns"]-ns)/1e9
        assert delay>0
        direct=direct_calls(next_event,sel,attached,statements,index)
        direct={i:line for i,line in direct.items() if inside(r["pool"],i)}
        end=done[nxt]
        following=diagnostics.get(nxt,{})
        used={i for i,line in direct.items() if end["status"]=="finished" or
              (end["body_started"] and following.get("line",0)>line)}
        examples["direct"].append((r,set(direct)))
        examples["reached"].append((r,used))
        trials.append(dict(target=t,actor=r["actor"],probe=pid,next=nxt,stage=r["stage"],
                           local=int(r["local"]),goal=int(r["goal"]),command=int(r["command"]),
                           delay_s=round(delay,3),status=end["status"],direct=len(direct),
                           reached=len(used),authored=int(authorship)))
        truth=set()
        if authorship and next_event["utc_ns"]<submit[t]["utc_ns"]:
            future={z for z in after[pid] if by_pid[z]["utc_ns"]<submit[t]["utc_ns"]
                    and by_pid[z]["utc_ns"]-ns<=600*10**9}
            truth={i for i,v in available.items() if v["first_probe"]==nxt}
            later={i for i,v in available.items() if v["first_probe"] in future}
            examples["next"].append((r,truth))
            examples["three"].append((r,later))
            examples["unseen"].append((r,{i for i in truth if not inside(r["shown"],i)}))
            examples["unloaded"].append((r,{i for i in truth if cats[i]["provider"] not in r["scope"]}))
        for i in sorted(set(direct)|truth):
            c=cats[i]
            detail.append(dict(target=t,actor=r["actor"],high=r["high"],core=r["core"],probe=pid,
                next_probe=nxt,delay_s=round(delay,3),next_status=end["status"],provider=c["provider"],
                name=c["name"],in_previous_closure=int(c["provider"] in r["scope"]),
                displayed=int(inside(r["shown"],i)),accepted_first=int(i in truth),direct=int(i in direct),
                line=direct.get(i,""),past_line_or_finished=int(i in used),
                initial_scope=available[i]["initial_scope"] if i in truth else "",
                **{p:r["ranks"][p].index(i)+1 if i in r["ranks"].get(p,[]) else "" for p in POLICIES}))
    assert len(examples["start"])==247 and sum(len(x) for r,x in examples["start"])==1073
    write("feedback.csv",trials)
    write("new-citations.csv",detail)
    print(exclusions)
    return examples,cats


def summary(rows,k,p):
    sent=hits=successful=total=positive=0
    targets=set()
    cases=set()
    for r,truth in rows:
        items=r["ranks"].get(p,[])[:k]
        intersection=truth.intersection(items)
        sent+=len(items)
        total+=len(truth)
        positive+=bool(truth)
        hits+=len(intersection)
        if intersection:
            targets.add(r["target"])
            cases.update((r["target"],i) for i in intersection)
            successful+=1
    return dict(trials=len(rows),positive=positive,gold=total,shown=sent,hits=hits,
                positive_hits=successful,targets=len(targets),unique_hits=len(cases))


def main():
    examples,cats=collect()
    counts=[]
    start=[]
    for name,items in examples.items():
        for g in ("all","worker","high","core"):
            rows=items if g=="all" else [(r,v) for r,v in items if r[g]]
            for k in (1,4,8):
                for p in POLICIES:
                    counts.append(dict(stage=name,group=g,k=k,policy=p,**summary(rows,k,p)))
        if name in ("open","start","once"):
            for r,v in items:
                start.append(dict(stage=name,target=r["target"],high=r["high"],core=r["core"],
                    actor=r["actor"],probe=r["probe"],gold=len(v),**{p:len(v.intersection(r["ranks"].get(p,[])[:4])) for p in POLICIES}))
    write("metrics.csv",counts)
    write("targets.csv",start)
    for name in examples:
        for group in ("all","high","core"):
            results=[x for x in counts if x["stage"]==name and x["group"]==group and x["k"]==4]
            a=results[0]
            print(name,group,a["trials"],a["positive"],a["gold"],[x["hits"] for x in results])


if __name__=="__main__":
    main()
