"""Read one campaign timeline in append order. No inference from temporal proximity."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json


def _actor(event):
    return event.get("thread_id") or event.get("agent_id")


def key(event, target):
    who = _actor(event)
    if who and event.get("attempt_id"):
        return (event.get("campaign_id"), bool(event.get("thread_id")), who, event["attempt_id"], target)


def _same_hit(d, h):
    expected = h["id"] if h.get("origin") == "generated" else "-"
    return (expected == d["provider"] and h.get("hit_id") == d["hit_id"]
            and h["name"] == d.get("name")
            and (not d.get("version") or h["version"] == d["version"]))


def _metadata(hit):
    return {k:hit[k] for k in ("origin", "backend", "version", "kind", "scope_hash",
                               "probe_id", "canonical") if k in hit}


def _history(row, decision, index, seq):
    """Explicit IDs disambiguate. Other sightings are history, never assignment."""
    ref = decision.get("retrieval_id")
    if ref:
        row["declared_retrieval_id"] = ref
        row["receipt_link"] = "same_attempt" if row["retrieval"] else "unmatched"
    if not decision.get("thread_id") or not row["hit_id"]:
        return
    source = decision.get("retrieval_target")
    if source is not None:
        # Explicit, verifiable target transitions only. Never relax the default join.
        scope = (decision.get("campaign_id"), decision["thread_id"], source)
        if (not ref or not source or source == row["target"] or not row["agent_id"]
                or not row["version"] or row["choice"] == "draft"):
            return
        for pos, request, hit in index.get((scope, row["hit_id"]), ()):
            if (pos < seq and request["event_id"] == ref and request.get("receipt")
                    and request.get("agent_id") == row["agent_id"] and request.get("thread_id") == row["thread_id"]
                    and hit.get("origin") == "generated" and hit.get("state") == "selected"
                    and _same_hit(decision, hit)):
                row["receipt_link"] = "cross_target"
                row["cross_target_retrieval"] = dict(_metadata(hit), target=source, attempt_id=request["attempt_id"])
                row["evidence_events"].append(ref)
                break
        return
    previous = {}
    for pos, request, hit in index.get((_scope(decision), row["hit_id"]), ()):
        if pos >= seq:
            break
        if (request["attempt_id"] != row["attempt_id"] and hit.get("version")
                and _same_hit(decision, hit)):
            previous[request["event_id"]] = (request, hit)
    if not previous:
        return
    row["earlier_retrieval_ids"] = list(previous)
    if ref in previous:
        request, hit = previous[ref]
        row["receipt_link"] = "cross_attempt"
        row["earlier_retrieval"] = dict(_metadata(hit), attempt_id=request["attempt_id"])


def _cross_attempt(events, rows):
    """Keep these decisions separate from the historical same-attempt report."""
    linked = [r for r in rows if r.get("receipt_link") == "cross_attempt"]
    proxies = [dict(r, retrieval=r["earlier_retrieval"], evidence_events=[r["declared_retrieval_id"]])
               for r in linked]
    if proxies:
        _prediction(events, proxies)
        for row, proxy in zip(linked, proxies):
            row["earlier_retrieval"]["prediction"] = proxy["prediction"]
    verified, imports = defaultdict(set), set()
    for row in linked:
        if row["superseded"]:
            continue
        for result in row["outcomes"]:
            if not result["current"] or result["verification"] not in ("passed", "verified"):
                continue
            verified[row["choice"]].add(row["target"])
            if row["choice"] == "import" and result["version_match"]:
                imports.add((row["target"],row["provider"]))
    return dict(explicit_decisions=len(linked),
                explicit_demand_decisions=sum(
                    r["earlier_retrieval"]["prediction"].get("probe_link")=="linked" for r in linked),
                current_targets_by_choice={k:sorted(v) for k,v in verified.items()},
                current_verified_direct_imports=len(imports),
                unmatched_receipts=sum(r.get("receipt_link")=="unmatched" for r in rows),
                earlier_hit_observations=sum(bool(r.get("earlier_retrieval_ids")) for r in rows),
                multiple_earlier_requests=sum(len(r.get("earlier_retrieval_ids",[]))>1 for r in rows))


def _digest(value, suffix=""):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True) + suffix
    return hashlib.sha256(raw.encode()).hexdigest()


def _named_references(selected, current, versions, history, submitters, finished, linked_demands):
    """Find pre-submission exposures to names in surviving proof commands.

    This is independent of decisions and cannot establish kernel use, priority
    or sole discovery. Indexed aliases use the binding and environment, and
    providers must match the actual version in the consumer's import closure.
    """
    if __package__:
        from .work import usage_examples as syntax
    else:
        from work import usage_examples as syntax
    if current.keys() != selected.keys() or any(
            _digest(v) != versions[t] for t,v in selected.items()):
        raise ValueError("Selection does not match committed versions")
    # Catalog versions of ordinary providers include native.encode's newline.
    catalog = {t:_digest(v, "\n") for t,v in selected.items()}
    visible = {}
    for t in selected:
        todo, deps = [t], {}
        while todo:
            v = selected[todo.pop()]
            for p in v["imports"]:
                if p not in deps:
                    deps[p] = catalog[p]
                    todo.append(p)
            for lib in v.get("libraries", []):
                version = _digest(lib)
                deps["Library_"+version] = version
        visible[t] = deps

    hits = defaultdict(lambda: defaultdict(dict))
    spellings = defaultdict(set)
    for items in history.values():
        for pos, req, hit in items:
            t = req["target_ids"][0]
            run = current.get(t)
            if run not in submitters:
                continue
            start, actor = submitters[run]
            if (pos >= start or t not in actor["target_ids"] or
                    actor.get("campaign_id") != req.get("campaign_id") or
                    actor.get("thread_id") != req["thread_id"] or not actor.get("attempt_id")):
                continue
            f = finished.get(run, {})
            if not (f.get("status") == "passed" or
                    f.get("status") == "partial" and t in (f.get("verified") or [])):
                continue
            provider, name, version = hit.get("id"), hit.get("name"), hit.get("version")
            if not version or not name:
                continue
            if hit.get("origin") == "generated" and hit.get("state") == "selected":
                if visible[t].get(provider) != version:
                    continue
            elif (hit.get("origin") == "base" and hit.get("backend") == "index"
                    and hit.get("kind") == "fact"):
                name = hit.get("canonical") or name
            else:
                # Local observations, stale drafts and live queries do not
                # have a stable global binding in the submitted candidate.
                continue
            binding = hit["origin"], provider, name, version
            hits[t][binding][req["event_id"]] = req
            spellings[t, binding].add(hit["name"])

    details, ambiguous = [], 0
    for target, bindings in hits.items():
        names = Counter(k[2].split(".")[-1] for k in bindings)
        item = selected[target]
        code = syntax.mask_syntax(item["aux"] + "\n" + item["proof"])[0]
        mentioned = defaultdict(set)
        for qualifier, n, _, _ in syntax._references(code, names, syntax._ASSUMPTION.findall(code)):
            mentioned[n].add(qualifier)
        local = set(syntax._DECL.findall(code))
        run = current[target]
        attempt = submitters[run][1]["attempt_id"]
        qualified = defaultdict(set)
        for binding in bindings:
            origin, provider, name, version = binding
            token = name.split(".")[-1]
            for spelling in spellings[target, binding]:
                if "." in spelling:
                    qualified[spelling].add(binding)
            namespace = name.rpartition(".")[0] if origin == "base" else (
                provider if provider.startswith("Library_") else "Goal_"+provider)
            for q in mentioned[token]:
                if q and (q == namespace or namespace.endswith("."+q)):
                    qualified[q+"."+token].add(binding)
        for binding, records in bindings.items():
            origin, provider, name, version = binding
            token = name.split(".")[-1]
            if not mentioned[token]:
                continue
            # A qualifier can resolve one of several same-tail suggestions.
            # An unqualified spelling cannot disambiguate them, and Arch
            # has no special meaning as a wildcard namespace.
            exact = any(q and qualified[q+"."+token] == {binding} for q in mentioned[token])
            bare = "" in mentioned[token] and names[token] == 1 and token not in local
            if token in {"simps", "defs", "intros", "cases", "induct", "elims"}:
                ambiguous += 1
                continue
            if not (bare or exact):
                ambiguous += 1
                continue
            prior = [eid for eid,r in records.items() if r["attempt_id"] != attempt]
            details.append(dict(target=target, run=run, submission_attempt=attempt,
                origin=origin, provider=provider, name=name, version=version,
                retrieval_ids=list(records), earlier_retrieval_ids=prior,
                earlier_demand_retrieval_ids=[eid for eid in prior if eid in linked_demands]))
    return dict(bindings=len(details), ambiguous_bindings_skipped=ambiguous,
                targets=len({x["target"] for x in details}),
                earlier_attempt_bindings=sum(bool(x["earlier_retrieval_ids"]) for x in details),
                earlier_demand_bindings=sum(bool(x["earlier_demand_retrieval_ids"]) for x in details),
                earlier_demand_targets=sorted({x["target"] for x in details if x["earlier_demand_retrieval_ids"]}),
                details=details)


def _link(records, ref, matches):
    if not ref:
        return "absent"
    if ref not in records:
        return "missing"
    return "linked" if matches(records[ref]) else "mismatch"


def _scope(event):
    # A raw Probe can run in a different context from the target it diagnoses.
    targets = event.get("target_ids") or []
    target = event.get("logical_target") or (targets[0] if len(targets) == 1 else None)
    return event.get("campaign_id"), _actor(event), target


def _prediction(events, rows, linked_demands=None):
    """Audit explicit references in append order, including searches with zero hits."""
    probes, demands, rankings, retrieved = {}, {}, {}, {}
    probe_links, demand_links, ranking_links = {}, {}, {}
    matched_rankings = set()
    probe_fields = ("attempt_id", "probe_id", "status", "request_hash", "context_hash")
    request_fields = ("campaign_id", "producer", "invocation_id", "attempt_id", "target_ids",
                      "demand_id", "source_probe_id", "policy", "intent", "query_hash", "origin_filter")
    for e in events:
        kind, eid = e["event_type"], e["event_id"]
        if kind == "probe_finished":
            probes[eid] = e
        elif kind == "knowledge_demand":
            probe_links[eid] = _link(probes, e.get("probe_event_id"), lambda p:
                _scope(p) == _scope(e) and all(p.get(k) == e.get(k) for k in probe_fields))
            demands[eid] = e
        elif kind == "knowledge_ranked":
            # The caller may intentionally reuse feedback from an earlier attempt.
            demand_links[eid] = _link(demands, e.get("demand_id"), lambda d:
                _scope(d) == _scope(e)
                and (not e.get("source_probe_id") or d.get("probe_id") == e["source_probe_id"])
                and (not d.get("signal_hash") or d["signal_hash"] == e.get("query_hash")))
            rankings[eid] = e
        elif kind == "retrieved":
            ref = e.get("ranking_id")
            ranking_links[eid] = _link(rankings, ref, lambda r:
                _actor(r) == _actor(e) and all(r.get(k) == e.get(k) for k in request_fields)
                and r.get("returned") == len(e.get("hits", [])))
            if ranking_links[eid] == "linked":
                matched_rankings.add(ref)
                if (linked_demands is not None and demand_links[ref] == "linked"
                        and probe_links[e["demand_id"]] == "linked"):
                    linked_demands.add(eid)
            retrieved[eid] = e

    ranked_choices, demand_choices, verifications = Counter(), Counter(), Counter()
    promoted_choices, unavailable = Counter(), Counter()
    for event in events:
        if event["event_type"] == "knowledge_unavailable":
            unavailable[event.get("stage", "unknown")] += 1
    current_targets = defaultdict(set)
    ambiguous = 0
    for row in rows:
        if not row["retrieval"]:
            continue
        # A hit ID identifies content, not a request. Duplicate hits within one
        # request are fine. Never pick the most recent of several requests.
        ids = list(dict.fromkeys(eid for eid in row["evidence_events"] if eid in retrieved))
        if len(ids) != 1:
            ambiguous += 1
            row["prediction"] = dict(retrieval_ids=ids, ranking_link="ambiguous")
            continue
        eid = ids[0]
        request = retrieved[eid]
        ref = request.get("ranking_id")
        detail = row["prediction"] = dict(retrieval_id=eid, ranking_id=ref,
            ranking_link=ranking_links[eid], demand_id=request.get("demand_id"),
            source_probe_id=request.get("source_probe_id"))
        if ranking_links[eid] != "linked":
            continue
        rank = rankings[ref]
        choice = row["choice"]
        ranked_choices[choice] += 1
        detail.update(policy=rank.get("policy"), intent=rank.get("intent"),
                      changed=rank.get("changed"), demand_link=demand_links[ref])
        positions = [i for i, h in enumerate(request["hits"], 1) if h.get("hit_id") == row["hit_id"]]
        if len(positions) == 1:
            pos = positions[0]
            detail["position"] = pos
            if reason := request["hits"][pos-1].get("reason"):
                detail["reason"] = reason
            for score in rank.get("scores", ()):
                # In shadow mode the proposed helper is not necessarily the returned hit.
                if (score.get("output_slot") == pos and score.get("returned_hit_id") == row["hit_id"]
                        and rank.get("policy") == "on" and rank.get("status") == "ranked"):
                    detail["generated_position_before"] = score["old_position"]
                    detail["generated_position_after"] = score["new_position"]
                    if score["old_position"] > rank["generated_returned"]:
                        promoted_choices[choice] += 1
                        detail["entered_window"] = True
                    break
        if demand_links[ref] == "linked":
            did = rank["demand_id"]
            demand = demands[did]
            detail.update(demand_kind=demand.get("kind"), probe_link=probe_links[did],
                          probe_event_id=demand.get("probe_event_id"))
            if probe_links[did] == "linked":
                demand_choices[choice] += 1
        if row["superseded"]:
            continue
        # One record per decision and completed run, including negative choices.
        # These are outcomes of the whole candidate, never of a particular hit.
        for outcome in row["outcomes"]:
            status = outcome["verification"]
            if status and status != "unfinished":
                verifications[choice + "/" + status] += 1
            if outcome["current"] and status in ("passed", "verified"):
                current_targets[choice].add(row["target"])

    served = [rankings[r] for r in matched_rankings if demand_links[r] == "linked"
              and probe_links[rankings[r]["demand_id"]] == "linked"]
    return dict(demands=len(demands), actionable=sum(d.get("actionable") is True for d in demands.values()),
                queried_demands=len({r["demand_id"] for r in served}), demand_lookups=len(served),
                empty_demand_lookups=sum(not r["returned"] for r in served),
                promoted_into_window_decisions_by_choice=dict(promoted_choices), unavailable=dict(unavailable),
                demand_kinds=dict(Counter(d.get("kind") or "unknown" for d in demands.values())),
                rankings=len(rankings), changed=sum(r.get("changed") is True for r in rankings.values()),
                would_change=sum(r.get("would_change") is True for r in rankings.values()),
                ranking_statuses=dict(Counter(r.get("status") or "unknown" for r in rankings.values())),
                policies=dict(Counter(r.get("policy") or "unknown" for r in rankings.values())),
                intents=dict(Counter(r.get("intent") or "unknown" for r in rankings.values())),
                retrieved=len(retrieved), rankings_without_retrieval=len(rankings)-len(matched_rankings),
                probe_links=dict(Counter(probe_links.values())), demand_links=dict(Counter(demand_links.values())),
                ranking_links=dict(Counter(ranking_links.values())), ambiguous_hit_references=ambiguous,
                ranked_decisions_by_choice=dict(ranked_choices), demand_decisions_by_choice=dict(demand_choices),
                ranked_verifications_by_choice=dict(verifications),
                ranked_verified_current_targets_by_choice={k:len(v) for k,v in current_targets.items()})


def analyze(events, *, selected=None):
    jobs, runs, finished, current, accepted = {}, {}, {}, {}, {}
    prior_libraries = {}
    evidence, submissions = defaultdict(list), defaultdict(dict)
    decisions, seen, prediction_events = [], set(), []
    history, submitters, versions = defaultdict(list), {}, {}
    for i, e in enumerate(events):
        if e["event_id"] in seen:
            continue
        seen.add(e["event_id"])
        kind, run = e["event_type"], e.get("native_run_id")
        targets = e.get("target_ids") or []
        if kind in ("probe_finished", "knowledge_demand", "knowledge_ranked", "retrieved", "knowledge_unavailable"):
            prediction_events.append(e)
        if kind == "retrieved" and e.get("thread_id") and e.get("attempt_id") and len(targets)==1:
            for hit in e["hits"]:
                if hit.get("hit_id"):
                    history[_scope(e), hit["hit_id"]].append((i,e,hit))
        if kind == "helper_decision":
            decisions.append((i, e))
        elif kind in ("retrieved", "provider_read", "library_read", "worker_handoff", "draft_read", "peer_exchange", "proof_file", "probe_finished"):
            if kind == "probe_finished":
                targets = [e.get("logical_target")]
            for target in targets:
                if target and key(e, target):
                    evidence[key(e, target)].append((i, e))
        elif kind == "job_submitted":
            jobs[e["job_id"]] = i, e
            for target in targets:
                submissions[key(e, target)][e["job_id"]] = i
        elif kind == "native_started" and e["operation"] in ("check", "check-batch"):
            job = e.get("job_id")
            if job and job not in jobs:
                continue
            start, actor = jobs[job] if job else (i, e)
            submitters[run] = start, actor
            for target in targets:
                k = key(actor, target)
                submissions[k][job or run] = start
                runs.setdefault(k, []).append(run)
        elif kind == "native_finished":
            finished[run] = e
        elif kind == "selection_committed":
            if "previously_published" in e:
                prior_libraries[run] = set(e["previously_published"])
            for target in e["removed"]:
                current.pop(target, None)
            for target in e["added"] + e["replaced"]:
                current[target] = run
                versions[target] = e.get("versions", {}).get(target)
                accepted[run, target] = e.get("direct_dependencies", {}).get(target)

    rows, latest = [], {}
    for i, d in decisions:
        target, provider = d["target_ids"][0], d["provider"]
        k = key(d, target)
        sources = sorted(set(d.get("knowledge_sources", [])))
        refs = d.get("reference_hashes") or ([d["reference_hash"]] if d.get("reference_hash") else [])
        row = dict(event_id=d["event_id"], target=target, provider=provider, name=d.get("name"),
                   version=d.get("version"), attempt_id=d.get("attempt_id"), sources=sources,
                   choice=d["choice"], reason=d.get("reason"), observed=[], outcomes=[],
                   thread_id=d.get("thread_id"), agent_id=d.get("agent_id"),
                   reference_hash=d.get("reference_hash"), reference_hashes=refs, evidence_events=[],
                   hit_id=d.get("hit_id"), retrieval=None,
                   link="missing_identity_or_attempt", superseded=False)
        rows.append(row)
        if not k:
            continue
        for seq, item in evidence[k]:
            if seq >= i:
                break
            kind = item["event_type"]
            if kind == "probe_finished":
                if not d.get("hit_id") and item["status"] == "finished":
                    row["observed"].append(kind)
                    row["evidence_events"].append(item["event_id"])
                continue
            hits = item.get("hits", item.get("hints", []))
            if kind == "retrieved" and d.get("retrieval_target") is not None:
                continue
            if kind == "retrieved" and d.get("retrieval_id") and (
                    not d.get("hit_id") or item["event_id"] != d["retrieval_id"]):
                continue
            if kind == "retrieved" and d.get("hit_id"):
                for h in hits:
                    # Non-provider facts cannot be credited as declared imports.
                    if _same_hit(d,h):
                        row["observed"].append(kind)
                        row["evidence_events"].append(item["event_id"])
                        row["retrieval"] = _metadata(h)
                        break
                continue
            if kind == "peer_exchange":
                if item["action"] == "receive" and item["reference_hash"] in refs:
                    row["observed"].append("declared_receipt")
                    row["evidence_events"].append(item["event_id"])
                continue
            if kind == "proof_file":
                if item["action"] == "read":
                    row["observed"].append("attempt_file_read")
                    row["evidence_events"].append(item["event_id"])
                continue
            if kind in ("library_read", "provider_read", "draft_read"):
                access = item.get("access", {})
                if d.get("name") and "declarations" in access and access.get("main") != d["name"]:
                    name_hash = hashlib.sha256(d["name"].encode()).hexdigest()
                    if not any(r["name_hash"] == name_hash for r in access["declarations"]):
                        continue
                hits = [dict(id=item["provider"], version=item["version"])]
            if any(h["id"] == provider and (not d.get("version") or d["version"] == h["version"])
                   and (not d.get("name") or not h.get("name") or d["name"] == h["name"]) for h in hits):
                row["observed"].append(kind)
                row["evidence_events"].append(item["event_id"])
        row["observed"] = sorted(set(row["observed"]))
        _history(row, d, history, i)
        if not submissions[k]:
            row["link"] = "no_submission"
            continue
        if len(submissions[k]) != 1:
            row["link"] = "ambiguous_attempt"
            continue
        if i >= next(iter(submissions[k].values())):
            row["link"] = "late_decision"
            continue
        identity = k, provider, d.get("name")
        if provider == "-" and row["hit_id"]:
            # A local label such as eq may have a different binding in every
            # branch. Repeated lookups in the same scope share a version.
            hit = row["retrieval"] or row.get("earlier_retrieval")
            identity += ((hit["origin"], hit.get("scope_hash"), hit["version"])
                         if hit else ("unmatched", row["hit_id"]))
        if identity in latest:
            latest[identity]["superseded"] = True
        latest[identity] = row
        row["link"] = "linked"
        for run in runs.get(k, []):
            f = finished.get(run, {})
            status = f.get("status", "unfinished")
            if status == "partial":
                status = "verified" if target in (f.get("verified") or []) else "unverified"
            deps = accepted.get((run, target))
            edge = None if deps is None else provider in deps
            match = bool(edge and d.get("version") and d["version"] == deps[provider]) if deps is not None else None
            row["outcomes"].append(dict(run=run, verification=status,
                                        accepted=(run, target) in accepted, current=current.get(target) == run,
                                        direct_edge=edge, version_match=match))

    edges = {(t, p) for t, r in current.items() for p in (accepted[r, t] or {})}
    attributed = defaultdict(set)
    choices = Counter()
    for row in rows:
        if row["superseded"] or not any(o["current"] for o in row["outcomes"]):
            continue
        route = "+".join(row["sources"]) or "unknown"
        choices[row["choice"] + "/" + route] += 1
        if row["choice"] == "import" and any(
                o["current"] and o["version_match"] and o["verification"] in ("passed", "verified")
                for o in row["outcomes"]):
            attributed[row["target"], row["provider"]].update(row["sources"] or ["unknown"])
    routes = Counter()
    by_kind = defaultdict(Counter)
    for edge in edges:
        target, provider = edge
        run = current[target]
        route = "+".join(sorted(attributed[edge])) or "unknown"
        routes[route] += 1
        kind = "contract_import"
        if provider.startswith("Library_"):
            kind = ("unknown_publication" if run not in prior_libraries else
                    "existing_library" if provider in prior_libraries[run] else "new_library")
        by_kind[kind][route] += 1
    matched, accepted_targets = Counter(), defaultdict(set)
    for row in rows:
        evidence_hit = row["retrieval"]
        if not evidence_hit:
            continue
        category = evidence_hit["origin"] + "/" + evidence_hit["backend"]
        matched[category] += 1
        # Report associations with accepted attempts, including negative choices
        # separately. The hit itself is no proof-term or necessity evidence.
        if not row["superseded"] and any(o["current"] for o in row["outcomes"]):
            accepted_targets[category + "/" + row["choice"]].add(row["target"])
    linked_demands = set()
    report = dict(decisions=len(rows), declared_sources=sum(bool(r["sources"]) for r in rows),
                prediction=_prediction(prediction_events, rows, linked_demands),
                cross_attempt=_cross_attempt(prediction_events, rows),
                decisions_by_matched_origin_backend=dict(matched),
                current_targets_by_matched_origin_backend_choice={
                    category:sorted(ids) for category,ids in accepted_targets.items()},
                cross_target_receipts=sum(bool(r.get("cross_target_retrieval")) for r in rows),
                unmatched_hit_references=sum(bool(r["hit_id"]) and not r["retrieval"] and
                    not r.get("earlier_retrieval") and not r.get("cross_target_retrieval") for r in rows),
                links=dict(Counter(r["link"] for r in rows)), current_targets=len(current),
                targets_without_edge_log=sum(accepted[r, t] is None for t, r in current.items()),
                current_decisions_by_choice_and_source=dict(choices),
                direct_edges_by_kind_and_source={k:dict(v) for k,v in by_kind.items()},
                logged_direct_edges=len(edges), direct_edges_by_declared_source=dict(routes), rows=rows)
    if selected is not None:
        report["named_references"] = _named_references(
            selected, current, versions, history, submitters, finished, linked_demands)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("timeline")
    parser.add_argument("--selected", help="Check pre-submission name exposures against cutoff/selected.json")
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args()
    selected = None
    if args.selected:
        with open(args.selected) as stream:
            selected = json.load(stream)
    with open(args.timeline) as stream:
        report = analyze(map(json.loads, stream), selected=selected)
    if not args.details:
        report.pop("rows")
        report.get("named_references", {}).pop("details", None)
    print(json.dumps(report, indent=2, sort_keys=True))
