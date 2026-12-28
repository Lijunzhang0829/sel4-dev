"""Read-only screening of shared proof file signals in a frozen ProofMason campaign.

Pass STAGE with log/timeline.jsonl and home-location. Optionally supply the
relocated --codex-home. A literal path mention does not establish a read;
generated paths, scripts, aliases and unlogged operations can escape detection.
No transcripts, file paths, command bodies or message contents are returned.
"""
import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def audit(stage, home=None):
    stage = Path(stage)
    issues = Counter()
    timeline = Counter(dict.fromkeys((
        "proof_file_offer", "proof_file_read", "helper_decision_shared_file",
        "board_share", "draft_read", "peer_exchange_send", "peer_exchange_receive",
        "library_read", "board_need",
    ), 0))
    roles = defaultdict(set)
    workers = set()
    event_samples = defaultdict(list)
    seen_events = set()

    def records(stream, source):
        for raw in stream:
            try:
                row = json.loads(raw)
                if isinstance(row, dict):
                    yield row
                    continue
            except (ValueError, UnicodeError):
                pass
            issues[source + "_malformed"] += 1

    try:
        with (stage / "log/timeline.jsonl").open("rb") as stream:
            for row in records(stream, "timeline"):
                event_id = row.get("event_id")
                if not event_id:
                    issues["event_id_missing"] += 1
                    continue
                if event_id in seen_events:
                    continue
                seen_events.add(event_id)
                actor, tid = row.get("agent_id"), row.get("thread_id")
                if tid:
                    roles[tid]
                    if actor:
                        roles[tid].add(actor)
                        workers.add(actor)
                kind = row.get("event_type")
                if kind == "board_plan":
                    workers.update(row.get("workers") or [])
                elif kind == "board_join" and row.get("worker"):
                    workers.add(row["worker"])
                if kind == "helper_decision" and "shared_file" in (row.get("knowledge_sources") or []):
                    kind = "helper_decision_shared_file"
                elif kind in ("proof_file", "peer_exchange"):
                    kind += "_" + str(row.get("action"))
                    if kind not in timeline:
                        issues["unknown_channel_action"] += 1
                if kind in timeline:
                    timeline[kind] += 1
                    if len(event_samples[kind]) < 5:
                        event_samples[kind].append(fingerprint(event_id))
    except OSError:
        issues["timeline_unavailable"] += 1

    if not roles:
        issues["no_thread_mapping"] += 1
    mapped = {tid: next(iter(group)) for tid, group in roles.items() if len(group) == 1}
    if len(mapped) < len(roles):
        issues["ambiguous_or_missing_role"] += len(roles) - len(mapped)
    unmapped = workers - set(mapped.values())
    if unmapped:
        issues["roles_without_thread"] += len(unmapped)

    if home is None:
        try:
            pointer = (stage / "home-location").read_text().strip()
            if pointer:
                home = stage / pointer
        except (OSError, UnicodeError):
            pass
    if home:
        home = Path(home)
        if (home / ".codex").is_dir():
            home = home / ".codex"
    if not home or not home.is_dir():
        issues["codex_home_unavailable"] += 1

    tool = Counter(dict.fromkeys((
        "exec", "exec_command", "peer_path_mentions", "peer_path_without_artifact",
        "artifact_mentions", "native_send_message",
    ), 0))
    call_samples = []
    seen_calls = set()
    matched = set()
    scanned = set()
    for folder in ("sessions", "archived_sessions"):
        if not home:
            break
        for path in sorted((home / folder).rglob("rollout-*.jsonl")):
            try:
                with path.open("rb") as stream:
                    rows = records(stream, "session")
                    meta = next(rows, {})
                    tid = (meta.get("payload") or {}).get("id")
                    if meta.get("type") != "session_meta" or not tid:
                        issues["missing_session_meta"] += 1
                        continue
                    if tid not in mapped:
                        issues["session_without_role"] += 1
                        continue
                    matched.add(tid)
                    peers = workers - {mapped[tid]}
                    pattern = re.compile(r"(?<![\w.-])(?:/work/)?(?:"
                                         + "|".join(map(re.escape, sorted(peers))) + r")/[A-Za-z0-9_.-]")
                    for row in rows:
                        if row.get("type") != "response_item":
                            continue
                        item = row.get("payload") or {}
                        if item.get("type") not in ("custom_tool_call", "function_call"):
                            continue
                        name = (item.get("name") or "").split(".")[-1]
                        if name not in ("exec", "exec_command", "send_message"):
                            continue
                        call_id = item.get("call_id") or item.get("id")
                        if not call_id:
                            issues["missing_call_id"] += 1
                            continue
                        if (tid, call_id) in seen_calls:
                            continue
                        seen_calls.add((tid, call_id))
                        if name == "send_message":
                            tool["native_send_message"] += 1
                            continue
                        content = item.get("input", item.get("arguments"))
                        if name == "exec_command":
                            try:
                                args = json.loads(content) if isinstance(content, str) else content
                                content = args["cmd"] + "\n" + (args.get("workdir") or "")
                            except (ValueError, KeyError, TypeError):
                                issues["malformed_exec_command"] += 1
                                continue
                        if not isinstance(content, str):
                            issues["missing_tool_input"] += 1
                            continue
                        scanned.add(tid)
                        tool[name] += 1
                        cross = bool(peers and pattern.search(content))
                        artifact = bool(re.search(r"\bpm\s+artifact\b", content))
                        tool["peer_path_mentions"] += cross
                        tool["peer_path_without_artifact"] += cross and not artifact
                        tool["artifact_mentions"] += artifact
                        if (cross or artifact) and len(call_samples) < 20:
                            call_samples.append(dict(call_sha256=fingerprint(call_id),
                                                     peer_path=cross, artifact=artifact))
            except OSError:
                issues["session_unavailable"] += 1

    if matched != set(mapped):
        issues["missing_sessions"] += len(set(mapped) - matched)
    if scanned != matched:
        issues["sessions_without_exec"] += len(matched - scanned)
    signal = (tool["peer_path_mentions"] or tool["artifact_mentions"]
              or timeline["proof_file_offer"] or timeline["proof_file_read"]
              or timeline["helper_decision_shared_file"])
    status = "incomplete" if issues else "signals_observed" if signal else "no_signal_observed"
    return dict(status=status, issues=issues, timeline=timeline, tool_inputs=tool,
                coverage=dict(expected_threads=len(roles), mapped_threads=len(mapped),
                              matched_threads=len(matched), scanned_threads=len(scanned)),
                samples=dict(event_id_sha256=event_samples, tool_calls=call_samples),
                limits="Literal path and artifact mentions only. Neither file reads nor isolation are established.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", type=Path)
    parser.add_argument("--codex-home", type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.stage, args.codex_home), indent=2, sort_keys=True))
