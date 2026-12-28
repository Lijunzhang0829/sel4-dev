"""Audit the two paused runs from a ProofMason worktree root, one path per call."""
import hashlib
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, ".")
from regen.v5.work import usage_examples as syntax
sys.path.insert(0, "docs/pm-v5/prediction")
from legacy_demand import analyze


def read(path):
    return json.loads(path.read_bytes())


def digest(obj, suffix=""):
    return hashlib.sha256((json.dumps(obj, ensure_ascii=False, sort_keys=True)+suffix).encode()).hexdigest()


def refs(text, names):
    code = syntax.mask_syntax(text)[0]
    return {n for _, n, _, _ in syntax._references(code, names, syntax._ASSUMPTION.findall(code))}


def target(e):
    ids = e.get("target_ids", [])
    return e.get("logical_target") or (ids[0] if len(ids) == 1 else None)


def actor(e):
    return e.get("thread_id") or e.get("agent_id")


def body(root, e):
    raw = (root/"work"/e["diagnostic"]).with_name("input").read_bytes()
    *prefix, text = raw[34:].decode().split("\x01")
    assert raw[:32].decode() == e["probe_id"]
    assert digest([chr(raw[33]), prefix, text]) == e["request_hash"]
    return text


def audit(root):
    log = root/"log"
    for path, sha in read(log/"archive.json").items():
        assert hashlib.sha256((log/path).read_bytes()).hexdigest() == sha
    s = read(log/"cutoff/selected.json")
    integ = read(log/"integrity.json")
    assert integ["projection_ok"] and not integ["issues"]
    events = list(map(json.loads, (log/"timeline.jsonl").read_bytes().splitlines()))
    by = defaultdict(list)
    for i, e in enumerate(events):
        e["_seq"] = i
        by[e["event_type"]].append(e)
    assert len(events) == len({e["event_id"] for e in events})
    assert dict(Counter(e["event_type"] for e in events)) == integ["counts"]
    jobs = {e["job_id"]: e for e in by["job_submitted"]}
    final = {}
    for e in by["selection_committed"]:
        assert not (e["replaced"] or e["removed"])
        for t in e["added"]:
            assert digest(s[t]) == e["versions"][t] and t not in final
            final[t] = jobs[e["job_id"]] if e.get("job_id") else None
    assert final.keys() == s.keys()
    unqueued = sorted(t for t in final if final[t] is None)
    final = {t:e for t,e in final.items() if e}
    details = read(next((root/"analysis").glob("knowledge*.json")))
    pred = details["prediction"]
    assert pred["rankings_without_retrieval"] == 0
    probes = {p["probe_id"]: p for p in by["probe_finished"]}
    dem = {d["event_id"]: d for d in by["knowledge_demand"]}
    ranks = {r["event_id"]: r for r in by["knowledge_ranked"]}
    out = dict(run=root.name, without_submission=unqueued, config=read(log/"environment-manifest.json")["config"],
               targets=len(s), unfinished=integ["unfinished"], unknown_tail=integ["unknown_tail"],
               prediction=pred, retrieval_counts=Counter(e["ranking"] for e in by["retrieved"]),
               targets_by_decision={k: len(v) for k,v in
                   details["current_targets_by_matched_origin_backend_choice"].items()})
    facts = [e for e in by["retrieved"] if e["ranking"] == "fact"]
    obs = [o for e in facts for o in e["observations"]]
    misses = [o for o in obs if o["backend"]=="isabelle" and o["status"]=="error"]
    failed = Counter(o["name_hash"] for o in misses)
    exact = [e for e in facts if e["observations"] and all(
        o["status"]=="indexed" for o in e["observations"])]
    out["fact"] = dict(names=len(obs), calls=len(facts), fully_indexed=len(exact),
        by_status=Counter(o["backend"]+"/"+o["status"] for o in obs),
        live_error_distinct_names=len(failed), live_error_repetitions=len(misses)-len(failed),
        live_error_probes=len({o["probe_id"] for o in misses if o.get("probe_id")}),
        live_errors_same_thread_target_name_repeats=len(misses)-len({
            (actor(e),target(e),o["name_hash"]) for e in facts for o in e["observations"]
            if o["backend"]=="isabelle" and o["status"]=="error"}))
    ps = by["probe_finished"]
    failures = {o["probe_id"] for o in misses if o.get("probe_id")}
    acquired = {e["probe_id"]:e for e in by["probe_acquired"]}
    assert all(probes[k]["status"]=="error" for k in failures)
    out["fact"]["live_error_undefined_fact"] = sum(
        "Undefined fact" in (root/"work"/probes[k]["diagnostic"]).read_text(errors="replace")
        for k in failures)
    out["fact"]["live_error_execution_seconds"] = round(sum(probes[k]["seconds"] for k in failures),2)
    out["fact"]["live_error_queue_seconds"] = round(sum(acquired[k]["wait_seconds"] for k in failures),2)
    enqueued = {e["probe_id"]:e["_seq"] for e in by["probe_queued"]}
    cached = {target(p) for p in ps if p.get("commands_resumed") and p["status"]=="finished"
              and target(p) in final and p["_seq"]<final[target(p)]["_seq"]
              and s[target(p)]["proof"].strip() in body(root,p)}
    out["probes"] = dict(total=len(ps), status=Counter(e["status"] for e in ps),
        parsed=sum("commands_total" in e for e in ps),
        hits=sum(bool(e.get("commands_resumed")) for e in ps), final_proof_before_submit=sorted(cached),
        skipped=sum(e.get("commands_resumed",0) for e in ps),
        commands=sum(e.get("commands_total",0) for e in ps),
        skipped_helper=sum(e.get("commands_resumed",0) for e in ps if e.get("probe_purpose")=="helper"),
        timeouts=Counter(str(e.get("timeout_stage")) for e in ps if e.get("ml_timeout")))
    out["lookup_failures"] = Counter(
        "missing_probe" if e.get("probe_id") not in probes else
        (probes[e["probe_id"]].get("probe_purpose") or "?")+"/"+probes[e["probe_id"]]["status"]
        for e in by["knowledge_unavailable"])
    out["decision_examples"] = [
        [d["target"],d["attempt_id"],d["provider"],d["name"],d["choice"],
         d["prediction"].get("entered_window",False),bool(d["prediction"].get("demand_id")),
         any(o["current"] for o in d["outcomes"])]
        for d in details["rows"] if d.get("prediction",{}).get("entered_window")
        or d.get("prediction",{}).get("demand_id")]
    # Join earlier attempts only within one consumer and final submitting thread.
    # Count named uses in the consumer's proof and aux, never imported library bodies.
    seen, used = defaultdict(set), set()
    ranked, demand = Counter(), Counter()
    base_refs, base_dec = set(), set()
    outcome = set()
    for d in details["rows"]:
        if d["superseded"] or not d.get("retrieval") or d["choice"]!="local":
            continue
        if any(o["current"] and o["verification"] in ("passed","verified") for o in d["outcomes"]):
            outcome.add((d["target"],d["hit_id"]))
    names = {h["name"].split(".")[-1] for e in by["retrieved"] for h in e["hits"]}
    names.update(v["baseline"]["name"] for r in ranks.values() for v in r.get("scores", [])
                 if "baseline" in v)
    names -= {"simps","defs","intros","cases","induct","elims"}
    cited = {t:refs(v["aux"]+"\n"+v["proof"], names) for t,v in s.items()}
    def imports(t):
        item = s[t]
        # The catalog hashes native.encode (with newline). The commit ledger
        # and the content-addressed shared libraries hash the bare JSON value.
        versions = {k:digest(s[k],"\n") for k in item["imports"]}
        for lib in item.get("libraries", []):
            versions["Library_"+digest(lib)] = digest(lib)
        return versions

    direct = {t:imports(t) for t in s}

    def closure(t):
        versions = {}
        todo = [t]
        while todo:
            for k, v in direct[todo.pop()].items():
                if k not in versions and k in s:
                    todo.append(k)
                versions[k] = v
        return versions

    scope = {t:closure(t) for t in s}
    examples = []
    undefined = []
    changes = []
    for e in by["retrieved"]:
        t, who = target(e), actor(e)
        r = ranks[e["ranking_id"]] if e.get("ranking_id") else {}
        ok = bool(who and t in final and actor(final[t])==who and e["_seq"] < final[t]["_seq"])
        scores = {v["returned_hit_id"]: v for v in r.get("scores",[]) if v.get("returned_hit_id")}
        if r:
            assert actor(r)==who and target(r)==t and len(e["hits"])==r["returned"]
            ranked["before_final"] += ok
            ranked["changed_before_final"] += ok and r["changed"]
            ranked["changed_diagnostic"] += r["changed"] and bool(r.get("demand_id"))
            # Recover the same-width list immediately before the tie break.
            if ok and r["changed"]:
                def key(x):
                    return x["id"], x["name"], x["version"]
                actual = [h for h in e["hits"] if h["origin"]=="generated"]
                pre = {key(scores.get(h["hit_id"], {}).get("baseline",h)) for h in actual}
                post = {key(h) for h in actual}
                for label, pool in (("added",post-pre),("displaced",pre-post)):
                    for provider, name, ver in sorted(pool):
                        if ver and scope[t].get(provider)==ver and name in cited[t]:
                            changes.append([label,t,provider,name,e["attempt_id"]])
        did = e.get("demand_id")
        if did:
            d = dem[did]
            assert actor(d)==who and target(d)==t and e["source_probe_id"]==d["probe_id"]
            p = probes[d["probe_id"]]
            demand["calls_"+d["kind"]] += 1
            demand["nonempty_"+d["kind"]] += bool(e["hits"])
            demand["actionable_calls"] += d["actionable"]
            demand["nonempty"] += bool(e["hits"])
            demand["before_final_nonempty"] += ok and bool(e["hits"])
            if d["actionable"]:
                used.add(did)
            oldbody = body(root,p)
            if d["kind"] == "undefined_fact":
                logtext = (root/"work"/p["diagnostic"]).read_text()
                missing = analyze(p,p["status"],oldbody,logtext)["missing"]
                assert missing
                undefined.append(dict(target=t, missing=missing, event=e["event_id"],
                    arch=d["arch"], hits=[h["name"] for h in e["hits"]]))
            nxt = next((f for f in ps if actor(f)==who and target(f)==t and
                        f["probe_purpose"] in ("helper","proof") and f["_seq"]>e["_seq"]
                        and f["status"]!="service_lost" and f.get("request_hash") and
                        enqueued[f["probe_id"]]>e["_seq"]),None)
            next_refs = refs(body(root,nxt), names) if nxt else set()
            demand["nonempty_followed"] += bool(nxt and e["hits"])
        entering = []
        for h in e["hits"]:
            k, name = h["hit_id"], h["name"].split(".")[-1]
            index_fact = h.get("origin")=="base" and h.get("backend")=="index" and h.get("kind")=="fact"
            hit = ok and name in cited[t]
            key = (t,who)
            if hit and index_fact:
                base_refs.add((t,name))
                if (t,k) in outcome:
                    base_dec.add((t,name))
            score = scores.get(k)
            entered = bool(score and score["old_position"]>r["generated_returned"])
            if entered:
                entering.append(k)
                ranked["new_items"] += 1
                ranked["new_items_before_final"] += ok
            if did:
                demand["items_"+h["origin"]] += 1
            if did or entered:
                same_version = bool(t in s and h.get("version") and
                                    h["version"]==scope[t].get(h["id"]))
                final_ref = bool(hit and (index_fact or same_version))
                next_ref = bool(did and name in next_refs and name not in oldbody)
                if final_ref or next_ref:
                    examples.append(dict(t=t, name=h["name"], provider=h["id"], attempt=e["attempt_id"],
                        demand=bool(did), entered=entered, old=score and score["old_position"],
                        new=score and score["new_position"], appeared_before=k in seen[key],
                        named_in_source=bool(did and name in oldbody), next_new_name=next_ref,
                        final_reference=final_ref, closure_version_match=same_version,
                        prior_probe_mentions=any(
                            f["_seq"]<e["_seq"] and actor(f)==who and target(f)==t and
                            f.get("request_hash") and f["status"]!="service_lost" and
                            name in body(root,f) for f in ps),
                        retrieval=e["event_id"], next_probe=nxt["probe_id"] if did and nxt else None))
            seen[key].add(k)
        if entering:
            ranked["new_window"] += 1
            ranked["new_window_before_final"] += ok
    demand["unique_actionable"] = len(used)
    out["demand"], out["ranked"], out["examples"] = demand, ranked, examples
    out["named_changes"] = changes
    database = root/"work/state/foundation/base.sqlite"
    assert hashlib.sha256(database.read_bytes()).hexdigest() == read(log/"foundation.json")["sha256"]
    db = sqlite3.connect(database.resolve().as_uri()+"?mode=ro&immutable=1",uri=True)
    for row in undefined:
        event = next(e for e in by["retrieved"] if e["event_id"] == row["event"])
        tail = row["missing"].split(".")[-1]
        aliases = {v[0] for v in db.execute(
            "SELECT a.name FROM entries e JOIN aliases a ON a.entry=e.id "
            "WHERE e.tail=? AND e.kind='fact' AND a.kind='fact'",(tail,))}
        row["alternative_aliases"] = sorted(aliases - {row["missing"]})
        later = set()
        if row["alternative_aliases"]:
            for f in ps:
                if (actor(f)==actor(event) and target(f)==row["target"] and
                    f["probe_purpose"] in ("proof","helper") and f["status"]!="service_lost"
                    and f.get("request_hash") and enqueued[f["probe_id"]]>event["_seq"]):
                    code = syntax.mask_syntax(body(root,f))[0]
                    later.update(m[0] for m in syntax._WORD.finditer(code))
        row["later_spellings"] = sorted(later.intersection(row["alternative_aliases"]))
    db.close()
    out["undefined_fact"] = undefined
    paths = [i for i in examples if i["demand"] and i["next_new_name"] and i["final_reference"]]
    def summarize(rows):
        return dict(matches=len(rows), queries=len({i["retrieval"] for i in rows}),
                    targets=sorted({i["t"] for i in rows}))
    out["next_and_final"] = summarize(paths)
    out["no_prior_find_or_probe"] = summarize([
        i for i in paths if not i["prior_probe_mentions"] and not i["appeared_before"]])
    out["index_refs"] = dict(targets=len({t for t,n in base_refs}), pairs=len(base_refs),
        with_decision_targets=len({t for t,n in base_dec}), with_decision_pairs=len(base_dec),
        targets_with_decision=sorted({t for t,n in base_dec}))
    return out


if __name__ == "__main__":
    print(json.dumps(audit(Path(sys.argv[1])), indent=2, ensure_ascii=False))
