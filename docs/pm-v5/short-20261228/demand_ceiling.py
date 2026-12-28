"""Replay frozen --from-probe requests. Run with -B on trusted v5 archives only."""
from collections import Counter, defaultdict
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace


def read(path):
    return json.loads(path.read_bytes())


def audit(root, scratch):
    log = root / "log"
    for name, sha in read(log / "archive.json").items():
        assert hashlib.sha256((log/name).read_bytes()).hexdigest() == sha
    sys.path.insert(0, str(root/"work"))
    import board
    import knowledge_events as ke
    import knowledge_demand as kd
    import proof_library as pl
    import knowledge_graph as graph
    import foundation
    import native
    import usage_examples as parser
    fp = ke.tr.fingerprint
    indices, alias, canon = {}, {}, {}
    for code, dirname in (("1","foundation"), ("2","foundation-kernel")):
        folder = root/"work/state"/dirname
        if not folder.exists():
            continue
        db, env = foundation.active(folder)
        assert db and hashlib.sha256((folder/"base.sqlite").read_bytes()).hexdigest() == read(log/(dirname+".json"))["sha256"]
        indices[code] = (db,env)
        alias[env] = {k:"Base_"+str(v) for k,v in db.execute("SELECT name,entry FROM aliases WHERE kind='fact'")}
        canon[env] = {"Base_"+str(k):v for k,v in db.execute("SELECT id,canonical FROM entries WHERE kind='fact'")}
    inv = object.__new__(native.Inventory)
    inv.home = scratch
    inv.scope = "refine"
    inv.by_id = {c["id"]:c for c in read(root/"task/benchmark.json")["contracts"]}
    frozen = read(log/"cutoff/selected.json")
    data = {"drafts":{}, "owners":{}}
    events = list(map(json.loads, (log/"timeline.jsonl").read_bytes().splitlines()))
    by = defaultdict(list)
    for i,e in enumerate(events):
        e["_seq"] = i
        by[e["event_type"]].append(e)
    assert dict(Counter(e["event_type"] for e in events)) == read(log/"integrity.json")["counts"]
    approved = {}
    jobs = {e["job_id"]:e for e in by["job_submitted"]}
    for e in by["selection_committed"]:
        assert not e["replaced"] and not e["removed"]
        for t in e["added"]:
            assert fp(frozen[t]) == e["versions"][t] and t not in approved
            approved[t] = jobs.get(e["job_id"])
    assert approved.keys() == frozen.keys()
    probes = {e["probe_id"]:e for e in by["probe_finished"]}
    demands = {e["event_id"]:e for e in by["knowledge_demand"]}
    rankings = {e["event_id"]:e for e in by["knowledge_ranked"]}
    snapshots = [{}]
    version = {}
    for e in events:
        if e["event_type"]=="selection_committed":
            snap = {**snapshots[-1], **{t:frozen[t] for t in e["added"]}}
            snapshots.append(dict(sorted(snap.items())))
        version[e["_seq"]] = len(snapshots)-1
    graph_versions = {}
    for i,s in enumerate(snapshots):
        versions = {k:native.digest(native.encode(v)) for k,v in s.items()}
        versions.update({k:k[8:] for v in s.values() for k in native.libraries(v)})
        graph_versions[fp(versions)] = i

    def who(e):
        ids = e.get("target_ids") or []
        return (e.get("thread_id") or e["agent_id"],
                e.get("logical_target") or (ids[0] if len(ids)==1 else None))

    def input_text(e):
        path = root/"work"/e["diagnostic"]
        raw = path.with_name("input").read_bytes()
        *parts, text = raw[34:].decode().split(chr(1))
        assert raw[:32].decode() == e["probe_id"] and fp([chr(raw[33]),parts,text]) == e["request_hash"]
        return text

    def extract(d):
        p = probes[d["probe_id"]]
        assert p["event_id"] == d["probe_event_id"] and who(p)==who(d)
        diag = (root/"work"/p["diagnostic"]).read_bytes()
        assert hashlib.sha256(diag).hexdigest() == d["diagnostic_hash"]
        signal = ke._extract(dict(d,event_type="probe_finished"),d["status"],input_text(p),diag)
        assert fp(signal)==d["signal_hash"]
        return signal

    class Replay(board.Board):
        def find(self, *args, **kwargs):
            return super().find(*args, snapshot=(data,self.snapshot), **kwargs)

    catalog = Replay(inv)
    # Only virtualize the request store and the ranking hook. Capture all
    # eligible generated results before truncation. Auto uses discover here.
    def rerank(inv, selected, t, hits, limit, intent, query, signal, experiment):
        assert intent=="auto" and signal
        catalog.pool = hits
        return graph.rerank(inv,selected,t,hits,limit,"discover",signal,query=query)[0]

    ke.rerank = rerank
    ke.load = lambda inv, pid, t: catalog.feedback
    cache = {}

    def key(h):
        return h["id"],h["name"],h["version"]

    def replay(d, v, limit=4, origin="all"):
        tag = (d["event_id"],v,limit,origin)
        if tag in cache:
            return cache[tag]
        signal = extract(d)
        catalog.feedback = (dict(d,demand_id=d["event_id"]),signal)
        catalog.snapshot = snapshots[v]
        catalog.pool = []
        args = SimpleNamespace(from_probe=d["probe_id"],target=who(d)[1],origin=origin,
                               limit=limit,intent="auto")
        with ExitStack() as stack:
            top = pl.from_probe(catalog,args,stack,{})[0]
        code = d.get("locale_code","1" if d["arch"] else "0")
        base = kd.base_hits(signal,*indices[code],1000) if code in indices and origin!="generated" else []
        # Reconstruct the same mix before the only movable part (the tie break).
        # Neither the quota for base results nor an exact-name first slot moves.
        num = sum(h["origin"]=="generated" for h in top)
        plain = list(map(key,base[:len(top)-num]+catalog.pool[:num]))
        result = (list(map(key,top)),list(map(key,base+catalog.pool)),list(map(key,base[:4])),plain)
        assert set(result[0]) <= set(result[1])
        cache[tag] = result
        return result

    actual = defaultdict(list)
    status = Counter()
    for e in by["retrieved"]:
        if not e.get("demand_id"):
            continue
        d = demands[e["demand_id"]]
        assert who(e)==who(d) and d["_seq"] < e["_seq"]
        r = rankings[e["ranking_id"]]
        assert r["intent"]=="auto"
        snap = r.get("graph",{}).get("snapshot_hash")
        v = graph_versions[snap] if snap else version[e["_seq"]]
        assert v<=version[e["_seq"]]
        result = replay(d,v,r["limit"],r["origin_filter"])[0]
        assert result==list(map(key,e["hits"])), (who(e),e["event_id"],result,list(map(key,e["hits"])))
        status["retrieval_verified"] += 1
        actual[d["event_id"]].append(e)
    print(root.name,dict(status),file=sys.stderr,flush=True)
    answers = {}
    for eid,d in demands.items():
        if d["actionable"]:
            answers[eid] = replay(d,version[d["_seq"]])
    for db,env in indices.values():
        db.close()
    print(root.name,len(answers),"replayed",file=sys.stderr,flush=True)

    # Label after ranking. A reference is lexical evidence, not a kernel use.
    # Avoid collapsing different locales or unrelated generated providers.
    families = {"split","subst","cong","cases","step","sym","ext","induct","intros","elims","simps","defs"}
    generated = {name for top,pool,base,plain in answers.values() for p,name,v in pool if v not in canon}
    wanted = generated | {w.rsplit(".",1)[-1] for table in alias.values() for w in table}
    wanted -= families

    def references(text):
        code = parser.mask_syntax(text)[0]
        return {q+"."+n if q else n for q,n,_,_ in parser._references(
            code,wanted,parser._ASSUMPTION.findall(code))}

    def matches(words):
        labels = set()
        for w in words:
            for env, table in alias.items():
                if w in table:
                    labels.add((env,table[w]))
            short = w.split(".")[-1]
            if short in generated:
                labels.add(("generated",short))
        return labels

    def label(item):
        p,n,v = item
        return (v,p) if v in canon else ("generated",n)

    def binding(item):
        p,n,v = item
        return (p,canon[v][p],v) if v in canon else item

    def closure(t):
        visible = {}
        todo = [t]
        while todo:
            item = frozen[todo.pop()]
            for lib in native.libraries(item):
                visible[lib] = lib[8:]
            for dep in item["imports"]:
                if dep not in visible:
                    todo.append(dep)
                    visible[dep] = native.digest(native.encode(frozen[dep]))
        return visible

    final = {t:matches(references(f["aux"]+"\n"+f["proof"])) for t,f in frozen.items()}
    scope = {t:closure(t) for t in frozen}
    queues = defaultdict(list)
    texts = {}
    for e in by["probe_queued"]:
        if e["probe_purpose"] not in ("proof","helper"):
            continue
        queues[who(e)].append(e)
    for pid,p in probes.items():
        if p["status"]!="service_lost" and p.get("request_hash"):
            texts[pid] = input_text(p)
    seen = defaultdict(set)
    rows = []
    triggers = defaultdict(Counter)
    for e in events:
        pair = who(e)
        actor,t = pair
        kind = e["event_type"]
        if kind=="retrieved":
            seen[pair].update(label(key(h)) for h in e["hits"])
        if kind=="probe_finished" and e["probe_id"] in texts:
            # All previously completed bodies, including explicit thm queries.
            seen[pair].update(matches(m[0] for m in parser._WORD.finditer(texts[e["probe_id"]])))
        if kind!="knowledge_demand":
            continue
        eid = e["event_id"]
        counter = triggers[e["agent_id"]]
        counter["records"] += 1
        counter["queries"] += len(actual[eid])
        if not e["actionable"]:
            continue
        counter["actionable"] += 1
        counter["queried_unique"] += bool(actual[eid])
        time = e["_seq"]
        top,pool,base,plain = answers[eid]
        assert len(top)<=4
        nextq = next((q for q in queues[pair] if q["_seq"]>time),None)
        nxt = nextq and probes.get(nextq["probe_id"])
        job = approved.get(t)
        retained = bool(job and job["thread_id"]==actor and job["_seq"]>time)
        eligible = bool(nxt and nxt["probe_id"] in texts)
        if eligible:
            next_names = matches(references(texts[nxt["probe_id"]]))
        else:
            next_names = set()
        # The "retained" subset requires this new reference in the submitted
        # proof, and both attempts must precede that submission.
        checked = bool(eligible and retained and nextq["_seq"]<job["_seq"])
        seen_now = seen[pair]

        def score(items, boundary=None):
            values = set(map(binding,items))
            new = {x for x in values if label(x) not in seen_now}
            in_next = {x for x in new if eligible and label(x) in next_names}
            in_final = {x for x in new if retained and label(x) in final[t]
                        and (x[2] in canon or scope[t].get(x[0])==x[2])}
            if boundary is not None and not boundary:
                in_next = set()
            return dict(next=in_next, retained=(in_next & in_final) if checked else set(), later=in_final)

        actual_scores = defaultdict(set)
        for req in actual[eid]:
            if job and req["_seq"]>=job["_seq"] and retained:
                continue
            for k,v in score([key(h) for h in req["hits"]],bool(nextq and req["_seq"]<nextq["_seq"])).items():
                actual_scores[k].update(v)
        rows.append(dict(t=t,who=e["agent_id"],kind=e["kind"],id=eid,has_next=eligible,
                         checked=checked,retained=retained,returned=len(top),pool=len(pool),
                         used=bool(actual[eid]), actual=actual_scores, replay=score(top),
                         base=score(base), plain=score(plain), base_returned=len(base),
                         oracle=score(pool)))

    # For oracle, one query can display four items. One matched slot per
    # query already suffices for the target-coverage metric.
    def stats(group):
        result = dict(requests=len(group), targets=len({r["t"] for r in group}),
                      observed=sum(r["used"] for r in group),
                      nonempty=sum(bool(r["returned"]) for r in group),
                      returned=sum(r["returned"] for r in group), base_returned=sum(r["base_returned"] for r in group),
                      has_next=sum(r["has_next"] for r in group),
                      with_submission=sum(r["retained"] for r in group),
                      next_and_submission=sum(r["checked"] for r in group))
        for endpoint in ("next","retained","later"):
            result[endpoint] = {}
            for policy in ("actual","plain","replay","base","oracle"):
                hits = [(r["t"],r[policy].get(endpoint)) for r in group if r[policy].get(endpoint)]
                targets = {t for t,names in hits}
                result[endpoint][policy] = dict(queries=len(hits), targets=len(targets),
                    base_targets=len({t for t,names in hits if any(v in canon for _,_,v in names)}),
                    generated_targets=len({t for t,names in hits if any(v not in canon for _,_,v in names)}))
        return result

    grouped = dict(all=stats(rows))
    if "crefine" not in root.name:
        hard = read(Path("docs/pm-v5/reuse-audit/historical_groups.json"))["groups"]
        for k in ("high_probe","both","deadline_tail"):
            grouped[k] = stats([r for r in rows if r["t"] in hard[k]])
    def examples(k):
        return {policy:sorted({r["t"] for r in rows if r[policy].get(k)})
                for policy in ("actual","plain","replay","base","oracle")}

    witnesses = []
    for r in rows:
        if r["oracle"]["retained"] or r["actual"].get("retained"):
            witnesses.append(dict(demand=r["id"],t=r["t"],agent=r["who"],kind=r["kind"],
                **{p:sorted({n for _,n,_ in r[p].get("retained",())})
                   for p in ("actual","plain","replay","base","oracle")}))
    kinds = {k:stats([r for r in rows if r["kind"]==k]) for k in sorted({r["kind"] for r in rows})}
    for r in rows:
        for endpoint in ("next","retained","later"):
            for policy in ("base","replay","plain"):
                assert r[policy][endpoint] <= r["oracle"][endpoint]
    return dict(run=root.name,policy="archived",validation=status,triggers=triggers,
                groups=grouped,kinds=kinds,targets={k:examples(k) for k in ("next","retained","later")},
                witnesses=witnesses)


if __name__=="__main__":
    with TemporaryDirectory(prefix="pm-demand-") as tmp:
        print(json.dumps(audit(Path(sys.argv[1]).resolve(),Path(tmp)),indent=2,ensure_ascii=False))
