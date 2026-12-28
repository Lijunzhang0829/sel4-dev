"""Audit native peer creation from a campaign, without emitting conversation content."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path


def audit(home):
    calls = Counter()
    outputs = defaultdict(set)
    parents = {}
    roots = set()
    for sub in ("sessions", "archived_sessions"):
        for path in (home / sub).rglob("rollout-*.jsonl"):
            with path.open() as stream:
                meta = json.loads(next(stream))["payload"]
                tid = meta["id"]
                source = meta.get("source")
                spawn = (source.get("subagent", {}) if isinstance(source, dict) else {})
                if isinstance(spawn, dict) and "thread_spawn" in spawn:
                    parents[tid] = spawn["thread_spawn"]["parent_thread_id"]
                else:
                    roots.add(tid)
                for line in stream:
                    event = json.loads(line)
                    if event.get("type") != "response_item":
                        continue
                    item = event["payload"]
                    if item.get("type") in ("custom_tool_call_output", "function_call_output"):
                        if item.get("call_id"):
                            outputs[tid].add(item["call_id"])
                    if (tid in roots and item.get("type") == "function_call"
                            and item.get("name", "").endswith("spawn_agent")):
                        args = json.loads(item["arguments"])
                        mode = args.get("fork_turns", "omitted")
                        calls[mode if mode in ("none", "all", "omitted") else "invalid"] += 1
    matches = {t: len(outputs[t] & outputs[p]) for t, p in parents.items()}
    return dict(spawns=dict(calls), children=len(parents), inherited_call_ids=matches,
                passed=bool(parents) and set(parents.values()) <= roots
                and calls == Counter(none=len(parents)) and not any(matches.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("codex_home", type=Path)
    result = audit(parser.parse_args().codex_home)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["passed"] else 1)
