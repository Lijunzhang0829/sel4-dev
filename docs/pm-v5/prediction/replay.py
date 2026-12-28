"""Construct point-in-time rankings, without joining the eventual acceptance labels."""
from collections import Counter, defaultdict
import csv
import hashlib
import gzip
import json
import re

from diagnostic import extract
from rank import HERE, Index, inv
from local_drafts import HEAD, PROOF

TOOLS = HERE.parent / "activation/locality.csv"
REFS = HERE.parent / "substitution/reference-paths.csv"
ROOT = inv.ROOT


def local_statement(body, diag):
    if diag["kind"]=="partial":
        part = body
    elif diag["line"]>0:
        part = "\n".join(body.splitlines()[:diag["line"]])
    else:
        return ""
    code, display = inv.ci.mask_syntax(part, keep_cartouches=True)
    last = list(HEAD.finditer(code))
    if not last or not last[-1][1]:
        return ""
    m = last[-1]
    proof = PROOF.search(code,m.end())
    return display[m.start():proof.start() if proof else len(code)]


def mask(ids):
    value = bytearray(max(ids,default=0)//8+1)
    for i in ids:
        value[i//8] |= 1 << (i%8)
    return value.hex()


def load():
    timeline = (ROOT/"log/timeline.jsonl").read_bytes()
    digest = hashlib.sha256(timeline).hexdigest()
    assert digest == json.loads((REFS.parent/"assumptions.json").read_bytes())["timeline_sha256"]
    benchmark = (ROOT/"task/benchmark.json").read_bytes()
    assert hashlib.sha256(benchmark).hexdigest() == json.loads(
        (HERE.parent/"reuse-audit/historical_groups.json").read_bytes())["benchmark_sha256"]
    spec = {s["id"]:s for s in json.loads(benchmark)["contracts"]}
    events = sorted(map(json.loads,timeline.splitlines()),key=lambda e:e["utc_ns"])
    assert all(a["utc_ns"]<b["utc_ns"] for a,b in zip(events,events[1:]))
    return events, spec, digest


def visible_events(threads):
    # The availability clock includes a 1 ms margin on both sides.
    screens = inv.Screens(threads)
    return iter(sorted((ts,tid,n,text) for (tid,n),items in screens.text.items()
                       for ts,_,text in items))


def run():
    events,spec,digest = load()
    statements = {k:v["statement"] for k,v in spec.items()}
    idx = Index(spec)
    streams = {e["thread_id"] for e in events if e["event_type"]=="probe_queued"
               and e["probe_purpose"] in ("proof","helper")}
    pages = visible_events(streams)
    page = next(pages,None)
    shown, mentions, lru = defaultdict(set),defaultdict(set),defaultdict(list)
    calls, pending, entered, opening = defaultdict(list),{},set(),set()
    # Read only past-use identities from the separate forward-only access replay.
    with TOOLS.open() as f:
        for r in csv.DictReader(f):
            if r["stream"]=="binding":
                calls[r["event"]].append((r["provider"],r["version"],r["name"]))
    counts = Counter()
    records = []
    for e in events:
        k,ts = e["event_type"],e["utc_ns"]
        if k not in ("selection_committed","probe_queued","probe_finished","helper_decision",
                     "worker_handoff","retrieved","library_read","job_submitted"):
            continue
        while page and page[0]+inv.MS<ts:
            time,tid,n,text = page
            for i in idx.by_name.get(n,()):
                p,_ = idx.docs[i]
                head = idx.a.candidates[n][p][2]
                if idx.a.published[p]+inv.MS<time and head in text:
                    pattern = r"(?<![\w'])"+re.escape(head)+r"(?=\s|$)"
                    if re.search(pattern,text):
                        shown[tid].add(i)
            page = next(pages,None)
        if k=="selection_committed":
            idx.accept(e)
            continue
        if k!="probe_finished" and e.get("thread_id") in streams:
            tid=e["thread_id"]
            targets=[e["logical_target"]] if k=="probe_queued" else e.get("target_ids",[])
            for t in targets:
                if t not in spec or (tid,t) in opening:
                    continue
                opening.add((tid,t))
                pred,allowed=idx.rank(t,set(),shown[tid],lru[tid],set())
                records.append(dict(stage="open",target=t,actor=e["agent_id"],thread=tid,
                                    stamp=ts,probe=e["event_id"],pool=mask(allowed),shown=mask(shown[tid]),
                                    scope=[],ranks=pred,trigger=k))
                counts["open"]+=1
        if k not in ("probe_queued","probe_finished"):
            continue
        if e["probe_purpose"] not in ("proof","helper"):
            continue
        pid,t,tid = e["probe_id"],e["logical_target"],e["thread_id"]
        key = tid,t
        if t not in spec:
            counts["other"]+=1
            continue
        if k=="probe_queued":
            parts,body = inv.ci.read_request(e)
            manual = inv.ci.manual_prefix(e,parts,idx.a.entries,statements)
            scope = set(e["closure"])
            scope |= {p for q in scope for p in idx.a.dependencies[q] if p.startswith("Library_")}
            pending[pid] = body,scope
            if key not in entered:
                # The very first request supplies only its task identity, never its text.
                entered.add(key)
                pred, allowed = idx.rank(t,set(),shown[tid],lru[tid],set())
                records.append(dict(stage="start",target=t,actor=e["agent_id"],thread=tid,
                                    stamp=ts,probe=pid,pool=mask(allowed),shown=mask(shown[tid]),
                                    scope=[],ranks=pred))
                counts["start"]+=1
            mentions[key].update(inv.ci.ab.WORD.findall("\n".join([*manual,body])))
            for p,v,n in calls[pid]:
                assert idx.a.versions[p]==v
                if (p,n) in idx.address:
                    i = idx.address[p,n]
                    if i in lru[tid]:
                        lru[tid].remove(i)
                    lru[tid].append(i)
            continue
        body,scope = pending.pop(pid)
        if e["status"] not in ("partial","error"):
            counts[e["status"]]+=1
            continue
        diag = extract(e,body)
        kind = diag["kind"]
        counts[kind]+=1
        local = local_statement(body,diag)
        signals = [local,diag["goal"],diag["command"],diag["error"]]
        mentions[key].update(inv.ci.ab.WORD.findall("\n".join(signals)))
        pred,allowed = idx.rank(t,mentions[key],shown[tid],lru[tid],scope,*signals)
        records.append(dict(stage=kind,target=t,actor=e["agent_id"],thread=tid,stamp=ts,
                            probe=pid,pool=mask(allowed),shown=mask(shown[tid]),scope=sorted(scope),
                            line=diag["line"],timeout=bool(e["ml_timeout"]),ranks=pred,
                            local=bool(local),goal=bool(diag["goal"]),command=bool(diag["command"]),
                            signal_hash=inv.digest(json.dumps(signals,ensure_ascii=False))))
        if len(records)%500==0:
            print(len(records),len(idx.docs),flush=True)
    assert len(idx.docs)==2897 and not pending
    info = dict(timeline=digest,counts=counts,records=len(records))
    return info, records, idx


def save(info,records,idx):
    catalog = [dict(id=i,provider=p,name=n,version=idx.a.versions[p],published=idx.a.published[p])
               for i,(p,n) in enumerate(idx.docs)]
    with (HERE/"catalog.csv").open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(catalog[0]),lineterminator="\n")
        w.writeheader()
        w.writerows(catalog)
    data=b"".join((json.dumps(r,sort_keys=True,separators=(',',':'))+"\n").encode() for r in records)
    (HERE/"rankings.jsonl.gz").write_bytes(gzip.compress(data,compresslevel=6,mtime=0))
    info["ranking_sha256"]=hashlib.sha256(data).hexdigest()
    (HERE/"stream.json").write_text(json.dumps(info,indent=2)+"\n")
    print(info)


if __name__=="__main__":
    save(*run())
