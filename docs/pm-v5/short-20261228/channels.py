"""Audit delivery routes from frozen receipts. No proof, message or note text is exported."""
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, ".")
from regen.v5.collaboration import collaboration, messages


def read(path):
    return json.loads(path.read_bytes())


def audit(root):
    log = root / "log"
    for name, sha in read(log / "archive.json").items():
        assert hashlib.sha256((log/name).read_bytes()).hexdigest() == sha
    events = list(map(json.loads, (log/"timeline.jsonl").read_bytes().splitlines()))
    counts = Counter(e["event_type"] for e in events)
    assert counts == read(log/"integrity.json")["counts"]
    selected = read(log/"cutoff/selected.json")
    evidence = collaboration(events, selected)
    detail = evidence["details"]
    rows = {e["event_id"]: e for e in events}
    assert len(rows) == len(events)
    result = dict(run=root.name, targets=len(selected), unknown_tail=read(log/"integrity.json").get("unknown_tail"),
                  provider_updates=counts["provider_updates"])
    # A board view records that the event was displayed, not that it was read.
    seen = defaultdict(set)
    notes, shares = {}, {}
    board = read(root / "work/state/refine/board.json")
    records = {e["seq"]:e for e in board["events"]}
    for e in events:
        kind = e["event_type"]
        if kind in ("board_note","board_share"):
            if kind == "board_note":
                notes[e["seq"]] = e["worker"]
            else:
                shares[e["seq"]] = e["worker"]
        elif kind == "board_view" and e.get("agent_id"):
            for seq in e["event_seqs"]:
                seen[seq].add(e["agent_id"])
    for seq in notes:
        assert records[seq]["worker"] == notes[seq] and records[seq]["action"] == "note"
    drafts = [r for r in detail["drafts"] if r["publisher"] and r["reader"] and r["publisher"] != r["reader"]]
    imports = {(r["target"],r["provider"]) for r in detail["demands"]
               if r["final_import"] and r["before_submission"]}
    result["board"] = dict(notes=len(notes),
        notes_displayed_to_another_role=sum(bool(seen[k]-{v}) for k,v in notes.items()),
        long_notes=sum(len(records[k]["text"])>180 for k in notes),
        distinct_need_pairs=evidence["totals"]["demand_pairs"],
        needs_before_submission_in_direct_imports=len(imports),
        needs_before_submission_in_direct_imports_targets=len({t for t,p in imports}),
        shares=len(shares), draft_reads=len(detail["drafts"]), cross_role_draft_reads=len(drafts),
        handoffs=counts["worker_handoff"])
    result["library"] = dict(retrieved=counts["retrieved"], library_reads=counts["library_read"],
        unique_published=evidence["totals"]["distinct_libraries"],
        multi_target=evidence["totals"]["libraries_with_multiple_targets"])
    # A sender may cite the provider while a receiver cites the consumer.
    # Keep same-target matches separately for comparison with collaboration.py.
    sent = {}
    jobs = {e["job_id"]:i for i,e in enumerate(events) if e["event_type"]=="job_submitted"}
    receipts = []
    paired = defaultdict(set)
    for i, e in enumerate(events):
        if e["event_type"] != "peer_exchange":
            continue
        ref, sender, peer = e["reference_hash"], e["agent_id"], e["peer"]
        if e["action"] == "send":
            assert ref not in sent
            sent[ref] = e
            continue
        prev = sent.get(ref)
        if not prev or prev["agent_id"] != peer or prev["peer"] != sender:
            continue
        consumer, = e["target_ids"]
        producer, = prev["target_ids"]
        paired[ref].add(consumer == producer)
        final = detail["final"].get(consumer, {})
        receipts.append(dict(target=consumer, sender=peer, recipient=sender, send_event=prev["event_id"],
            receive_event=e["event_id"], before_submission=i < jobs.get(final.get("job"), -1),
            final_thread=e.get("thread_id") and e["thread_id"] == final.get("submit_thread")))
    offered = [r for r in detail["files"] if r["reader"] and any(p != r["reader"] for p in r["offered_by"])]
    def before(rows):
        return sorted({r["target"] for r in rows if r["before_submission"]})
    result["messages"] = dict(actions=Counter(e["action"] for e in events if e["event_type"]=="peer_exchange"),
                              paired_send_ids=len(paired), same_target_send_ids=sum(True in v for v in paired.values()),
                              cross_target_only=sum(True not in v for v in paired.values()),
                              paired_before_submission_targets=before(receipts),
                              received_by_submitter_targets=before([r for r in receipts if r["final_thread"]]))
    assert set(before([r for r in detail["messages"] if r["send_event"]])) <= set(before(receipts))
    home = root/"home-location"
    if home.exists():
        path = Path(home.read_text().strip())/".codex"
        if (path/"sessions").is_dir():
            result["messages"]["native"] = {k:v for k,v in messages(path).items() if k!="routes"}
    result["files"] = dict(actions=Counter(e["action"] for e in events if e["event_type"]=="proof_file"),
        cross_role_reads=len(offered), cross_role_final_before_submission=before([r for r in offered if r["matches_final"]]))
    result["assists"] = []
    for aid, task in board.get("assistance",{}).items():
        r = dict(id=aid, target=task["target"], owner=task["owner"], helper=task["helper"], status=task["status"])
        result["assists"].append(r)
        if "artifact" not in task:
            continue
        file = task["artifact"]
        path = (root/"work"/file["path"]).resolve()
        assert path.is_relative_to((root/"work").resolve())
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != file["sha256"]:
            r.update(file_verified=False)
            continue
        raw = path.read_bytes()
        assert raw.strip()
        linked = [e for e in events if e.get("assist_id")==aid and e["event_type"]=="board_assist_complete"]
        assert len(linked)==1 and linked[0]["file_hash"]==file["sha256"]
        r.update(file_verified=True, bytes=len(raw), probe=task.get("probe",{}).get("status"),
                 contained_in_library=sorted(t for t,item in selected.items()
                    if any(raw.decode().strip() in lib["aux"] for lib in item.get("libraries",[]))))
        # Temporal proximity and direction only. Do not infer message content.
        start = linked[0]["utc_ns"]
        target = task["target"]
        linked_messages = {k for msg in receipts if msg["target"]==target and msg["sender"]==task["helper"]
                  and msg["recipient"]==task["owner"] and rows[msg["send_event"]]["utc_ns"] >= start
                  for k in (msg["send_event"],msg["receive_event"])}
        times = defaultdict(list)
        for e in events:
            if e["utc_ns"]<start:
                continue
            kind = e["event_type"]
            if e["event_id"] in linked_messages:
                label = "exchange_"+e["action"]
            elif kind=="proof_file" and file["sha256"] == e["file_hash"] and target in e["target_ids"]:
                label = "file_"+e["action"]+"_"+e["match"]
            elif kind=="board_assist_integrate" and e["assist_id"]==aid:
                label = "integrate"
            elif kind=="job_submitted" and e["job_id"]==detail["final"].get(target,{}).get("job"):
                label = "submit"
            elif kind=="selection_committed" and target in e["added"]:
                label = "select"
            else:
                continue
            times[label].append(round((e["utc_ns"]-start)/1e9,1))
        r["seconds_after_complete"] = dict(times)
    if "crefine" not in root.name:
        hard = set(read(Path("docs/pm-v5/reuse-audit/historical_groups.json"))["groups"]["both"])
        result["hard"] = dict(predefined=len(hard), accepted=sorted(hard & selected.keys()),
            received_by_submitter=sorted(hard.intersection(result["messages"]["received_by_submitter_targets"])),
            paired_before_submission=sorted(hard.intersection(before(receipts))))
    return result


if __name__ == "__main__":
    print(json.dumps(audit(Path(sys.argv[1]).resolve()),indent=2,ensure_ascii=False))
