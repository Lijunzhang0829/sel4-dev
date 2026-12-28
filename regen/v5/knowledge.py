"""Read one campaign timeline in append order. No inference from temporal proximity."""
import argparse
from collections import Counter, defaultdict
import json


def _actor(event):
    return event.get("thread_id") or event.get("agent_id")


def key(event, target):
    who = _actor(event)
    return (who, event.get("attempt_id"), target) if who and event.get("attempt_id") else None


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


def _prediction(events, rows):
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


def analyze(events):
    jobs, runs, finished, current, accepted = {}, {}, {}, {}, {}
    prior_libraries = {}
    evidence, submissions = defaultdict(list), defaultdict(dict)
    decisions, seen, prediction_events = [], set(), []
    for i, e in enumerate(events):
        if e["event_id"] in seen:
            continue
        seen.add(e["event_id"])
        kind, run = e["event_type"], e.get("native_run_id")
        targets = e.get("target_ids") or []
        if kind in ("probe_finished", "knowledge_demand", "knowledge_ranked", "retrieved", "knowledge_unavailable"):
            prediction_events.append(e)
        if kind == "helper_decision":
            decisions.append((i, e))
        elif kind in ("retrieved", "library_read", "worker_handoff", "draft_read", "peer_exchange", "proof_file", "probe_finished"):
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
                accepted[run, target] = e.get("direct_dependencies", {}).get(target)

    rows, latest = [], {}
    for i, d in decisions:
        target, provider = d["target_ids"][0], d["provider"]
        k = key(d, target)
        sources = sorted(set(d.get("knowledge_sources", [])))
        row = dict(event_id=d["event_id"], target=target, provider=provider, name=d.get("name"),
                   version=d.get("version"), attempt_id=d.get("attempt_id"), sources=sources,
                   choice=d["choice"], reason=d.get("reason"), observed=[], outcomes=[],
                   thread_id=d.get("thread_id"), agent_id=d.get("agent_id"),
                   reference_hash=d.get("reference_hash"), evidence_events=[],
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
            if kind == "retrieved" and d.get("hit_id"):
                for h in hits:
                    # Non-provider facts cannot be credited as declared imports.
                    expected = h["id"] if h.get("origin") == "generated" else "-"
                    if (expected == provider and h.get("hit_id") == d["hit_id"]
                            and h["name"] == d.get("name")
                            and (not d.get("version") or h["version"] == d["version"])):
                        row["observed"].append(kind)
                        row["evidence_events"].append(item["event_id"])
                        row["retrieval"] = {field:h[field] for field in
                            ("origin","backend","version","kind","scope_hash","probe_id","canonical")
                            if field in h}
                continue
            if kind == "peer_exchange":
                if (item["action"] == "receive" and d.get("reference_hash")
                        and d["reference_hash"] == item["reference_hash"]):
                    row["observed"].append("declared_receipt")
                    row["evidence_events"].append(item["event_id"])
                continue
            if kind == "proof_file":
                if item["action"] == "read":
                    row["observed"].append("attempt_file_read")
                    row["evidence_events"].append(item["event_id"])
                continue
            if kind in ("library_read", "draft_read"):
                hits = [dict(id=item["provider"], version=item["version"])]
            if any(h["id"] == provider and (not d.get("version") or d["version"] == h["version"])
                   and (not d.get("name") or not h.get("name") or d["name"] == h["name"]) for h in hits):
                row["observed"].append(kind)
                row["evidence_events"].append(item["event_id"])
        row["observed"] = sorted(set(row["observed"]))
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
            hit = row["retrieval"]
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
    return dict(decisions=len(rows), declared_sources=sum(bool(r["sources"]) for r in rows),
                prediction=_prediction(prediction_events, rows),
                decisions_by_matched_origin_backend=dict(matched),
                current_targets_by_matched_origin_backend_choice={
                    category:sorted(ids) for category,ids in accepted_targets.items()},
                unmatched_hit_references=sum(bool(r["hit_id"]) and not r["retrieval"] for r in rows),
                links=dict(Counter(r["link"] for r in rows)), current_targets=len(current),
                targets_without_edge_log=sum(accepted[r, t] is None for t, r in current.items()),
                current_decisions_by_choice_and_source=dict(choices),
                direct_edges_by_kind_and_source={k:dict(v) for k,v in by_kind.items()},
                logged_direct_edges=len(edges), direct_edges_by_declared_source=dict(routes), rows=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("timeline")
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args()
    with open(args.timeline) as stream:
        report = analyze(map(json.loads, stream))
    if not args.details:
        report.pop("rows")
    print(json.dumps(report, indent=2, sort_keys=True))
