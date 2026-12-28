"""Replay exact-name rebind opportunities from archived ProofMason events.

Run python3 -B docs/pm-v5/activation/rebind.py at the repository root.
No Isabelle process, model, or access to selected.json. Only score() opens labels.
"""
from collections import Counter, defaultdict
import csv
from hashlib import sha256
import json
from pathlib import Path
import re
from statistics import median
import sys

HERE = Path(__file__).resolve().parent
PREV = HERE.parent / "substitution"
sys.path.insert(0, str(PREV))
import citations as syntax

ROOT = syntax.ROOT
NS = 10**9


def save(name, rows):
    with (HERE / name).open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def phase(count):
    # Same progress thresholds as retirement/README.md, without splitting batches.
    return "before216" if count < 216 else "216to258" if count < 259 else "259plus"


def publish(e, selected, attached, names, versions):
    """Read only the newly accepted records from this historical batch."""
    assert not e["removed"] and not e["replaced"]
    rid = e["native_run_id"]
    assert re.fullmatch("[0-9a-f]{32}", rid)
    batch = json.loads((ROOT / "work/state/refine/runs" / rid / "manifest.json").read_bytes())["inputs"]
    items = {}
    for t in e["added"]:
        item = batch[t]
        assert t not in selected and syntax.digest(item) == e["versions"][t]
        selected[t] = items[t] = item
        versions[t] = sha256((json.dumps(item, sort_keys=True, ensure_ascii=False)+"\n").encode()).hexdigest()
        attached[t] = set()
        for lib in item.get("libraries", []):
            p = syntax.ab.library_id(lib)
            attached[t].add(p)
            if p not in versions:
                items[p] = lib
                versions[p] = p[8:]
    for p, item in items.items():
        for kind, n, _ in syntax.ab.declarations(item["aux"]):
            if kind in syntax.ab.HELPERS:
                names[n].add(p)
                yield p, n


def calls(e, selected, specs, attached, names, watching):
    """Find local names without a final citation list. Only replay queued input."""
    parts, body = syntax.read_request(e)
    manual = syntax.manual_prefix(e, parts, selected, specs)
    visible = set(e["closure"]).union(*(attached[t] for t in e["closure"]))
    # Restrict to provisional names (and names already being followed).
    prefix_names = {n for part in manual for n, _, _ in syntax.declarations(part)}
    code = syntax.mask_syntax(body)[0]
    decls = list(syntax.DECL.finditer(code))
    assumptions = {m[1] for m in syntax._ASSUMPTION.finditer(code)}
    local = prefix_names | assumptions | {m[1] for m in decls}
    candidates = set(syntax.ab.WORD.findall(body)) & (local | watching)
    if not candidates:
        return visible, {}
    blocks = [m.start() for m in syntax.BLOCK.finditer(code)]
    found = {}
    for qualifier, n, pos, cmd in syntax.references(body, candidates):
        if n in found:
            continue
        start = max((b for b in blocks if b < cmd), default=cmd)
        early = [m for m in decls if m[1] == n and m.start() < start]
        in_scope = visible & names.get(n, set())
        if n in prefix_names:
            origin = "other_prefix"
        elif early:
            origin = "local_body"
        elif n in assumptions and syntax.earlier_assumption(parts, manual, body[:cmd], n)[1]:
            origin = "assumption"
        else:
            origin = "no_local"
        bound = next(iter(in_scope)) if len(in_scope) == 1 and origin == "no_local" and not qualifier else ""
        found[n] = origin, bound, body.count("\n", 0, pos) + 1
    return visible, found


def replay():
    """No future outcomes are used to select a name, provider, subscriber or alert."""
    benchmark = (ROOT / "task/benchmark.json").read_bytes()
    specs = {x["id"]: x["statement"] for x in json.loads(benchmark)["contracts"]}
    data = (ROOT / "log/timeline.jsonl").read_bytes()
    events = sorted(map(json.loads, data.splitlines()), key=lambda x: x["utc_ns"])
    assert len({e["event_id"] for e in events}) == len(events)
    assert all(a["monotonic_ns"] < b["monotonic_ns"] for a, b in zip(events, events[1:]))
    selected, attached, versions, published = {}, {}, {}, {}
    names, waiting, watching = defaultdict(set), defaultdict(set), defaultdict(set)
    first, alerts = {}, {}
    probes, decisions, searches, reads = (defaultdict(list) for _ in range(4))
    finishes, jobs, accepted = {}, {}, {}
    for e in events:
        k, ts = e["event_type"], e["utc_ns"]
        tid = e["thread_id"]
        if k == "selection_committed":
            additions = list(publish(e, selected, attached, names, versions))
            for t in e["added"]:
                accepted[t] = e
                published[t] = e
                for lib in attached[t]:
                    published.setdefault(lib, e)
            e["progress"] = len(selected)
            for p, n in additions:
                for stream in waiting.get(n, ()):
                    if stream[0] not in selected:
                        alerts[stream, n, p] = ("publication", ts, len(selected))
        elif k == "job_submitted":
            jobs[e["job_id"]] = e
            e["progress"] = len(selected)
        elif k == "probe_finished":
            finishes[e["probe_id"]] = e
        elif k == "probe_queued" and e["probe_purpose"] in {"proof", "helper"}:
            t = e["logical_target"]
            stream = t, tid
            if t in selected:
                continue
            visible, sites = calls(e, selected, specs, attached, names, watching[stream])
            e["progress"] = len(selected)
            probes[stream].append((e, visible, sites))
            for n, (source, _, _) in sites.items():
                if source == "no_local" or n in watching[stream]:
                    continue
                first[stream, n] = e
                waiting[n].add(stream)
                watching[stream].add(n)
                for p in names.get(n, ()):
                    alerts[stream, n, p] = ("first_use", ts, len(selected))
        elif k == "helper_decision" and e["choice"] == "import":
            p, n = e["provider"], e["name"]
            if e.get("version") and versions.get(p) == e["version"] and p in names.get(n, ()):
                for t in e["target_ids"]:
                    decisions[(t,tid), n, p].append(e)
        elif k == "retrieved":
            for t in e["target_ids"]:
                searches[t, tid].append(e)
        elif k == "library_read" and e.get("version") and e["version"] == versions.get(e["provider"]):
            for t in e["target_ids"]:
                reads[(t,tid), e["provider"]].append(e)
    assert selected.keys() == specs.keys() == accepted.keys()
    meta = dict(campaign=ROOT.name, benchmark_sha256=sha256(benchmark).hexdigest(),
                timeline_sha256=sha256(data).hexdigest(), events=len(events), accepted=len(accepted),
                tracked_names=len(first), probes=sum(map(len, probes.values())),
                alerts=Counter(v[0] for v in alerts.values()))
    return meta, first, alerts, probes, finishes, searches, reads, decisions, jobs, published, accepted


def score(state):
    meta, first, alerts, probes, finishes, searches, reads, decisions, jobs, published, accepted = state
    labels = (PREV / "reference-paths.csv").read_bytes()
    meta["labels_sha256"] = sha256(labels).hexdigest()
    refs = list(csv.DictReader(labels.decode().splitlines()))
    groups = json.loads((HERE.parent / "reuse-audit/historical_groups.json").read_bytes())
    assert meta["benchmark_sha256"] == groups["benchmark_sha256"]
    assert meta["timeline_sha256"] == json.loads((PREV / "assumptions.json").read_bytes())["timeline_sha256"]
    first_jobs = {}
    for job in jobs.values():
        for t in job["target_ids"]:
            first_jobs.setdefault((t, job["thread_id"]), job)
    cohort = [r for r in refs if r["evidence"] in ("assumption", "local_body", "other_prefix")]
    assert len(cohort) == 574 and sum(r["evidence"] == "assumption" for r in cohort) == 332
    rows, matched = [], set()
    for label in cohort:
        t, p, n = label["target"], label["provider"], label["name"]
        commit, pub = accepted[t], published[p]
        job = jobs[commit["job_id"]]
        stream = t, job["thread_id"]
        key = stream, n, p
        initial = first[stream, n]
        assert initial["probe_id"] == label["first_probe"], (t, n)
        start, release, cut = initial["utc_ns"], pub["utc_ns"], job["utc_ns"]
        assert start < cut and int(release < cut) == int(label["available"])
        assert int(release < start) == int(label["pub_before_probe"])
        trigger = max(start, release)
        stage = "ready" if release < start else "arrived" if release < cut else "late"
        if stage != "late":
            method, when, count = alerts[key]
            assert when == trigger and method == ("publication" if stage == "arrived" else "first_use")
            matched.add(key)
        else:
            assert key not in alerts or alerts[key][1] >= cut
            method, count = "", None
        trace = probes[stream]
        found = next(calls[n] for e, _, calls in trace if e == initial)
        assert found[0] == label["evidence"] and found[2] == int(label["first_line"]), (t,n,found)
        next_probes = [(e, scope, calls) for e, scope, calls in trace if trigger < e["utc_ns"] < cut]
        named = [(e, calls[n]) for e, _, calls in next_probes if n in calls]
        loaded = [e for e, scope, _ in next_probes if p in scope]
        bound = [e for e, (_, resolved, _) in named if resolved == p]
        done = [e for e in bound if finishes[e["probe_id"]]["status"] == "finished"
                and finishes[e["probe_id"]]["utc_ns"] < cut]
        repeated = [e for e, (origin, _, _) in named if origin != "no_local"]
        imports = [e for e in decisions[key] if e["utc_ns"] < cut]
        prior = [e for e in imports if e["utc_ns"] <= trigger]
        fresh = [e for e in imports if trigger < e["utc_ns"]]
        before_import = [e for e,_,_ in next_probes if not imports or e["utc_ns"] < imports[0]["utc_ns"]]
        current = [e for e in imports if e["attempt_id"] == job["attempt_id"]]
        later_queries = [e for e in searches[stream] if trigger < e["utc_ns"] < cut]
        later_found = [e for e in later_queries if any(h["id"] == p and h["name"] == n and h["state"] == "selected"
                                                     for h in e["hits"])]
        later_reads = [e for e in reads[stream,p] if trigger < e["utc_ns"] < cut]
        changed = next((e for e,_,_ in next_probes if e["attempt_id"] != initial["attempt_id"]), None)
        def remaining(e):
            return round((cut - e["utc_ns"])/NS, 3) if e else ""
        def delay(e):
            return round((e["utc_ns"] - trigger)/NS, 3) if e else ""
        def event_id(seq, field="probe_id"):
            return seq[0][field] if seq else ""
        row = dict(target=t, provider=p, name=n, source=label["evidence"], high=int(label["high"]),
                   core=int(label["core"]), comparison=label["assumption_match"] or label["first_declaration_statement"],
                   stage=stage, actor=initial["agent_id"], thread=stream[1], first_probe=initial["probe_id"],
                   first_line=found[2], first_result=finishes[initial["probe_id"]]["status"],
                   first_body_started=int(bool(finishes[initial["probe_id"]].get("body_started"))),
                   first_progress=initial["progress"], first_phase=phase(initial["progress"]),
                   release_event=pub["event_id"], release_progress=pub["progress"], publish_phase=phase(pub["progress"]),
                   submit_event=job["event_id"], submit_progress=job["progress"], submit_phase=phase(job["progress"]),
                   direct=int(label["direct"]), same_commit=int(pub == commit),
                   before_first_submit=int(trigger < first_jobs[stream]["utc_ns"]),
                   first_to_release_s=round((release-start)/NS,3), release_to_submit_s=remaining(pub),
                   first_to_submit_s=remaining(initial), trigger=method, trigger_progress=count if method else "",
                   lead_s=round((cut-trigger)/NS,3) if method else "", next_probes=len(next_probes),
                   next_id=event_id([e for e,_,_ in next_probes]),
                   next_lead_s=remaining(next_probes[0][0]) if next_probes else "",
                   trigger_to_next_s=delay(next_probes[0][0]) if next_probes else "",
                   next_attempt_lead_s=remaining(changed), same_attempt=int(any(
                       e["attempt_id"]==initial["attempt_id"] for e,_,_ in next_probes)),
                   next_calls=len(named), next_call=event_id([e for e,_ in named]),
                   next_call_lead_s=remaining(named[0][0]) if named else "",
                   next_local=event_id(repeated), next_loaded=event_id(loaded), next_bound=event_id(bound),
                   next_finished=event_id(done), next_bound_lead_s=remaining(bound[0]) if bound else "",
                   import_prior=event_id(prior,"event_id"), import_after=event_id(fresh,"event_id"),
                   import_lead_s=remaining(fresh[0]) if fresh else "",
                   trigger_to_import_s=delay(fresh[0]) if fresh else "",
                   probes_before_import=len(before_import),
                   import_current=event_id(current,"event_id"),
                   query=event_id(later_queries,"event_id"), hit=event_id(later_found,"event_id"),
                   read=event_id(later_reads,"event_id"), final_field=label["final_field"], final_line=label["final_line"])
        rows.append(row)
    # Alert volumes are counted across ALL threads, including inactive contributors.
    # These are audit labels, never used to suppress a replay trigger.
    traffic = []
    for key, (trigger, when, count) in sorted(alerts.items()):
        (t, tid), n, p = key
        job = jobs[accepted[t]["job_id"]]
        traffic.append(dict(target=t, thread=tid, name=n, provider=p, trigger=trigger, progress=count,
                            utc_ns=when, submit_thread=int(tid == job["thread_id"]),
                            before_submit=int(when < job["utc_ns"]), matched=int(key in matched)))
    assert sum(x["matched"] for x in traffic) == len(matched)
    return meta, rows, traffic


def dist(numbers):
    values = sorted(float(x) for x in numbers if x != "")
    return dict(n=len(values), min=min(values), median=round(median(values),3), max=max(values),
                **{f"at_least_{s}s":sum(x >= s for x in values) for s in [30,60,300,600]}) if values else dict(n=0)


def stats(rows):
    result = dict(combinations=len(rows), targets=len({r["target"] for r in rows}),
                  initial_probes=len({r["first_probe"] for r in rows}),
                  publications=len({r["release_event"] for r in rows}),
                  subscription_batches=len({(r["target"],r["release_event"]) for r in rows}),
                  stages=Counter(r["stage"] for r in rows))
    for k in ("direct","same_commit","before_first_submit","first_body_started","next_probes","same_attempt",
              "next_calls","next_local","next_loaded","probes_before_import",
              "next_bound","next_finished","import_prior","import_after","import_current","query","hit","read"):
        result[k] = sum(bool(r[k]) for r in rows)
    result["next_or_import"] = sum(bool(r["next_probes"] or r["import_after"]) for r in rows)
    result["bound_or_import"] = sum(bool(r["next_bound"] or r["import_after"]) for r in rows)
    result["no_next_60s"] = sum(bool(r["lead_s"] != "" and r["lead_s"] >= 60 and not r["next_probes"]) for r in rows)
    result["next_targets"] = len({r["target"] for r in rows if r["next_probes"]})
    for k in ("lead_s","next_lead_s","next_call_lead_s","next_bound_lead_s","import_lead_s",
              "trigger_to_import_s","trigger_to_next_s"):
        result[k] = dist(r[k] for r in rows)
    return result


def main():
    meta, rows, traffic = score(replay())
    report = {"meta":meta, "groups":{}, "traffic":{}}
    for trigger in ("first_use","publication"):
        records = [r for r in traffic if r["trigger"] == trigger]
        report["traffic"][trigger] = dict(
            emitted=len(records), streams=len({(r["target"],r["thread"]) for r in records}),
            batches=len({(r["target"],r["thread"],r["utc_ns"]) for r in records}),
            before=sum(r["before_submit"] for r in records),
            owner_before=sum(r["before_submit"]*r["submit_thread"] for r in records),
            matched=sum(r["matched"] for r in records))
    for group in ("all","high","core"):
        sample = [r for r in rows if group=="all" or r[group]]
        breakdown = report["groups"][group] = {}
        for source in ("all","assumption","declaration"):
            subset = [r for r in sample if source=="all" or (r["source"]=="assumption") == (source=="assumption")]
            breakdown[source] = {stage:stats([r for r in subset if stage=="all" or r["stage"]==stage])
                                 for stage in ("all","ready","arrived","late")}
    report["first_phase"] = {p:stats([r for r in rows if r["first_phase"]==p])
                             for p in ("before216","216to258","259plus")}
    arrivals = [r for r in rows if r["stage"]=="arrived"]
    batches = defaultdict(list)
    for r in arrivals:
        batches[r["target"], r["release_event"]].append(r)
    windows = []
    for (t, release), batch in sorted(batches.items()):
        assert len({(r["thread"],r["lead_s"],r["next_probes"]) for r in batch}) == 1
        row = {k:batch[0][k] for k in ("target","release_event","high","core","publish_phase","lead_s",
                                      "next_probes","next_lead_s","trigger_to_next_s")}
        row.update(combinations=len(batch), providers=len({r["provider"] for r in batch}),
                   names=" ".join(sorted(r["name"] for r in batch)),
                   repeat=sum(bool(r["next_calls"]) for r in batch),
                   imports=sum(bool(r["import_after"]) for r in batch))
        windows.append(row)
    report["arrival_windows"] = dict(windows=len(windows), lead_s=dist(r["lead_s"] for r in windows),
                                     next_probe=sum(bool(r["next_probes"]) for r in windows),
                                     import_record=sum(bool(r["imports"]) for r in windows))
    report["arrivals_by_target"] = {t:stats([r for r in arrivals if r["target"]==t])
                                    for t in sorted({r["target"] for r in arrivals})}
    report["arrivals_by_release_phase"] = {p:stats([r for r in arrivals if r["publish_phase"]==p])
                                            for p in report["first_phase"]}
    save("rebind.csv",rows)
    save("rebind-alerts.csv",traffic)
    save("rebind-windows.csv",windows)
    (HERE/"rebind.json").write_text(json.dumps(report,indent=2,sort_keys=True)+"\n")
    print(json.dumps(meta),report["traffic"])
    print(report["groups"]["all"]["all"]["arrived"])


if __name__=="__main__":
    main()
