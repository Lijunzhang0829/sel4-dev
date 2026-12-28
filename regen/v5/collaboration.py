"""Offline collaboration evidence for one completed campaign. Never export payloads."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path

if __package__:
    from .knowledge import analyze
else:
    from knowledge import analyze


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def messages(home):
    """Use only envelope metadata. Prefer the parent copy of inherited calls."""
    sessions = []
    for folder in ("sessions", "archived_sessions"):
        for f in (home / folder).rglob("rollout-*.jsonl"):
            with f.open() as stream:
                meta = json.loads(next(stream))["payload"]
            src = meta["source"]
            spawn = src.get("subagent", {}) if isinstance(src, dict) else {}
            if not isinstance(spawn, dict):
                continue
            role = spawn.get("thread_spawn", {}).get("agent_path", "/root")
            sessions.append((role.count("/"), role, f))
    roles = {role for _,role,_ in sessions}
    calls, inbox = set(), set()
    routes = defaultdict(Counter)
    skipped = 0
    for _, role, f in sorted(sessions):
        with f.open() as stream:
            for line in stream:
                if 'send_message' not in line and 'agent_message' not in line:
                    continue
                e = json.loads(line)
                p = e["payload"]
                if e["type"] != "response_item":
                    continue
                if p["type"] == "function_call" and p["name"] == "send_message":
                    if p["call_id"] in calls:
                        continue
                    calls.add(p["call_id"])
                    try:
                        dest = json.loads(p["arguments"])["target"]
                    except (ValueError, KeyError, TypeError):
                        skipped += 1
                        continue
                    if role + "/" + dest in roles:
                        dest = role + "/" + dest
                    routes[role, dest]["send_calls"] += 1
                elif (p["type"] == "agent_message" and p["recipient"] == role
                      and p["id"] not in inbox and p["content"]
                      and p["content"][0].get("text", "").splitlines()[:1] == ["Message Type: MESSAGE"]):
                    inbox.add(p["id"])
                    routes[p["author"], role]["inbox_records"] += 1
    return dict(sessions=len(sessions), send_calls=len(calls), inbox_records=len(inbox),
                unreadable_destinations=skipped, routes=[dict(sender=a, recipient=b, **v)
                for (a,b), v in sorted(routes.items())])


def collaboration(events, selected):
    seen, unique = set(), []
    for e in events:
        if e["event_id"] not in seen:
            seen.add(e["event_id"])
            unique.append(e)
    knowledge = analyze(unique)
    position = {e["event_id"]:i for i,e in enumerate(unique)}
    board_refs = {e["seq"]:e for e in unique if e["event_type"].startswith("board_") and "seq" in e}
    board_views = defaultdict(list)
    def before_submission(target, event_id):
        run = current.get(target, (None,))[0]
        submission = submitters.get(run)
        if not submission:
            return None
        return position[event_id] < position[submission["event_id"]]
    jobs, submitters, current = {}, {}, {}
    offers, sends, shares = defaultdict(list), {}, {}
    receipts, files, drafts, demands, transfers = [], [], [], [], []
    counts, views = Counter(), Counter()
    for e in unique:
        kind = e["event_type"]
        counts[kind] += 1
        ids = e.get("target_ids") or []
        actor = e.get("agent_id")
        if kind == "job_submitted":
            jobs[e["job_id"]] = e
        elif kind == "native_started":
            submitters[e["native_run_id"]] = jobs.get(e["job_id"]) if e.get("job_id") else e
        elif kind == "selection_committed":
            for t in e["removed"]:
                current.pop(t, None)
            for t in e["added"] + e["replaced"]:
                current[t] = (e["native_run_id"], e["versions"][t])
        elif kind == "board_view":
            views.update(e["event_seqs"])
            for seq in e["event_seqs"]:
                board_views[seq].append(e)
        elif kind == "board_share":
            shares[ids[0], e["version"]] = e
        elif kind == "draft_read":
            s = shares.get((e["provider"], e["version"]))
            drafts.append(dict(event=e["event_id"], provider=e["provider"], targets=ids,
                               reader=actor, publisher=s["worker"] if s else None))
        elif kind == "board_need":
            demands.append(dict(event=e["event_id"], seq=e["seq"], target=ids[0], provider=e["provider"], requester=e["worker"]))
        elif kind == "board_assign":
            for t in ids:
                transfers.append(dict(seq=e["seq"], target=t, previous=e["previous"], successor=e["worker"]))
        elif kind == "peer_exchange":
            if e["action"] == "send":
                sends[ids[0], actor, e["peer"], e["reference_hash"]] = e
            else:
                sent = sends.pop((ids[0], e["peer"], actor, e["reference_hash"]), None)
                receipts.append(dict(target=ids[0], sender=e["peer"], recipient=actor,
                                     send_event=sent["event_id"] if sent else None,
                                     receive_event=e["event_id"], reference_hash=e["reference_hash"]))
        elif kind == "proof_file":
            versions = offers[ids[0], e["file_hash"]]
            if e["action"] == "offer":
                versions.append(e)
            else:
                files.append(dict(target=ids[0], reader=actor, event=e["event_id"],
                                  file_hash=e["file_hash"], match=e["match"],
                                  candidate=e["candidate_version"],
                                  offer_events=[v["event_id"] for v in versions],
                                  offered_by=sorted({v["agent_id"] for v in versions if v.get("agent_id")})))
    if set(selected) != set(current) or any(fingerprint(v) != current[t][1] for t,v in selected.items()):
        raise ValueError("Selection differs from timeline, use one complete campaign snapshot")
    final = {}
    for target, (run, version) in current.items():
        submit = submitters.get(run) or {}
        final[target] = dict(run=run, version=version, submitter=submit.get("agent_id"),
                             submit_thread=submit.get("thread_id"), job=submit.get("job_id"))
    for row in demands:
        row["final_import"] = row["provider"] in selected.get(row["target"], {}).get("imports", [])
        row["before_submission"] = before_submission(row["target"], row["event"])
        row["event_page_views"] = views[row["seq"]] if counts["board_view"] else None
    for row in receipts:
        row["before_submission"] = before_submission(row["target"], row["receive_event"])
    for row in files:
        row["before_submission"] = before_submission(row["target"], row["event"])
        row["matches_final"] = bool(row["candidate"] and current.get(row["target"], (None,None))[1] == row["candidate"])
    decisions = knowledge.pop("rows")
    paired = {r["receive_event"] for r in receipts if r["send_event"]}
    funnel = defaultdict(Counter)
    for d in decisions:
        group = "+".join(d["sources"]) or "unknown"
        bucket = funnel[group]
        bucket["evaluations"] += 1
        if d["superseded"]:
            bucket["superseded"] += 1
            continue
        if "board_exchange" in d["sources"] and d["reference_hashes"]:
            for seq, event in board_refs.items():
                if hashlib.sha256(str(seq).encode()).hexdigest() not in d["reference_hashes"]:
                    continue
                for view in board_views[seq]:
                    if (d["thread_id"] and view["thread_id"] == d["thread_id"]
                            and position[event["event_id"]] < position[view["event_id"]] < position[d["event_id"]]):
                        d["observed"].append("referenced_board_view")
                        d["evidence_events"].extend([event["event_id"], view["event_id"]])
                        break
        if paired.intersection(d["evidence_events"]):
            d["observed"].append("paired_message_receipt")
        bucket[d["link"]] += 1
        if any(o["verification"] in ("passed","verified") for o in d["outcomes"]):
            bucket["candidate_verified"] += 1
        if any(o["current"] for o in d["outcomes"]):
            bucket["candidate_current"] += 1
    knowledge["decision_funnel_by_declared_sources"] = {k:dict(v) for k,v in funnel.items()}
    libs = defaultdict(set)
    for t, item in selected.items():
        for lib in item.get("libraries", []):
            libs[fingerprint(lib)].add(t)
    def cross_file(r):
        return (r["before_submission"] and r["matches_final"] and r["reader"]
                and any(a != r["reader"] for a in r["offered_by"]))

    totals = dict(final_targets=len(final), missing_submitter=sum(not v["submitter"] for v in final.values()),
                  demand_pairs=len({(r["target"],r["provider"]) for r in demands}),
                  demand_pairs_in_final_imports=len({(r["target"],r["provider"]) for r in demands if r["final_import"]}),
                  distinct_libraries=len(libs), library_target_pairs=sum(map(len,libs.values())),
                  libraries_with_multiple_targets=sum(len(v)>1 for v in libs.values()),
                  paired_message_receipts=sum(bool(r["send_event"]) for r in receipts),
                  unmatched_message_sends=len(sends), file_reads_matching_final=sum(r["matches_final"] for r in files),
                  cross_agent_file_targets=len({r["target"] for r in files if cross_file(r)}))
    if not counts["proof_file"]:
        totals["file_reads_matching_final"] = totals["cross_agent_file_targets"] = None
    if not counts["peer_exchange"]:
        totals["paired_message_receipts"] = totals["unmatched_message_sends"] = None
    # Different observations can overlap on one target. Preserve the evidence type.
    per_target = defaultdict(set)
    for r in demands:
        if r["final_import"] and r["before_submission"]:
            per_target[r["target"]].add("board_demand_imported")
    for targets in libs.values():
        for t in targets:
            per_target[t].add("library_in_selection")
    for r in receipts:
        if r["send_event"] and r["before_submission"]:
            per_target[r["target"]].add("paired_message")
    for r in files:
        if cross_file(r):
            per_target[r["target"]].add("cross_agent_file_match")
    for t in final:
        final[t]["signals"] = sorted(per_target[t])
    totals["target_signal_combinations"] = dict(Counter(
        "+".join(row["signals"]) or "no_recorded_signal" for row in final.values()))
    relevant = {k:v for k,v in counts.items() if k.startswith("board_") or k in
                ("retrieved","library_read","worker_handoff","draft_read","proof_file","peer_exchange")}
    return dict(totals=totals, events=relevant, knowledge=knowledge,
                details=dict(final=final, demands=demands, transfers=transfers, drafts=drafts,
                             messages=receipts, files=files, decisions=decisions))

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign", type=Path)
    parser.add_argument("--codex-home", type=Path)
    parser.add_argument("--details", action="store_true")
    parser.add_argument("--target")
    parser.add_argument("--match-file", action="append", default=[], type=Path,
                        help="Check an archived /work-relative candidate or proof fragment against --target")
    args = parser.parse_args()
    selected = json.loads((args.campaign/"work/state/refine/selected.json").read_bytes())
    with (args.campaign/"log/timeline.jsonl").open() as stream:
        report = collaboration(map(json.loads, stream), selected)
    if args.codex_home:
        report["native_messages"] = messages(args.codex_home)
    if args.match_file:
        if args.target not in selected:
            parser.error("--match-file requires a selected --target")
        item = selected[args.target]
        root = (args.campaign/"work").resolve()
        checks = []
        for path in args.match_file:
            file = (root/path).resolve(strict=True)
            if root not in file.parents or not file.is_file():
                parser.error("Expected a regular file inside the campaign workspace")
            data = file.read_bytes()
            try:
                batch = json.loads(data)
            except ValueError:
                batch = None
            text = data.decode().strip()
            checks.append(dict(file_hash=hashlib.sha256(data).hexdigest(), file_bytes=len(data),
                               exact_candidate=isinstance(batch, dict) and batch.get(args.target) == item,
                               fragment=bool(text and any(text in field for field in
                                   [item["aux"], item["proof"]] + [v["aux"] for v in item.get("libraries", [])]))))
        report["archived_content_matches"] = checks
    if args.target:
        detail = report["details"]
        detail["final"] = {k:v for k,v in detail["final"].items() if k == args.target}
        for k, rows in detail.items():
            if k != "final":
                detail[k] = [r for r in rows if args.target == r.get("target") or args.target in r.get("targets", [])]
    elif not args.details:
        report.pop("details")
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()

