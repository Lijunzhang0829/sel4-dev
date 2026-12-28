"""Read-only pm find provenance. No shell execution or query text on disk."""

from bisect import bisect_right
from collections import defaultdict
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import shlex


# Only literal arguments and simple 'for v in ...; do ./pm find "$v"' forms.
_FIND = r"""\bpm\s+find\s+(?:--(?:target|limit)\s+\w+\s+)*"""
_ARG = re.compile(_FIND + r"""(?:"([^"\n]+)"|'([^'\n]+)'|([\w.']+))""")
_LOOP = re.compile(
    r"""\bfor\s+(\w+)\s+in\s+([^;\n]+);\s*do\s+(?:\./)?""" + _FIND + r""""?\$\1\b"""
)


def _args(command):
    for m in _ARG.finditer(command):
        literal = next(filter(None, m.groups()))
        if "$" not in literal and "`" not in literal:
            yield literal
    for m in _LOOP.finditer(command):
        try:
            words = shlex.split(m[2])
        except ValueError:
            continue
        yield from (w for w in words if w in m[2] and "$" not in w and "`" not in w)


def _events(stage, hashes=None):
    with (stage / "log/timeline.jsonl").open("rb") as stream:
        for line in stream:
            if b'"retrieved"' not in line:
                continue
            e = json.loads(line)
            if e["event_type"] == "retrieved" and (
                hashes is None or e["query_hash"] in hashes
            ):
                yield e["thread_id"], e["utc_ns"], e["query_hash"]


def _matches(stage, events):
    by_thread = defaultdict(list)
    for thread, ns, key in events:
        by_thread[thread].append((ns, key))
    home = Path((stage / "home-location").read_text().strip())
    for thread, rows in by_thread.items():
        # Restrict both filename and session metadata to threads in this run.
        if not re.fullmatch(r"[0-9a-f-]+", thread):
            continue
        calls = {}
        for path in (home / ".codex/sessions").glob(f"*/*/*/*-{thread}.jsonl"):
            with path.open("rb") as stream:
                meta = json.loads(next(stream))
                if meta["type"] != "session_meta" or meta["payload"]["id"] != thread:
                    continue
                for line in stream:
                    if b'"custom_tool_call"' not in line or b"pm find" not in line:
                        continue
                    item = json.loads(line)
                    p = item["payload"]
                    if (item["type"] != "response_item" or
                            p["type"] != "custom_tool_call" or p["name"] != "exec"):
                        continue
                    ts = datetime.fromisoformat(item["timestamp"].replace("Z", "+00:00"))
                    calls[round(ts.timestamp() * 1e9)] = p["input"]
        times = sorted(calls)
        for ns, key in rows:
            index = bisect_right(times, ns) - 1
            if index >= 0:
                # Require an exact digest match in the nearest preceding pm find
                # call of this same thread, including batched queries.
                for arg in _args(calls[times[index]]):
                    if sha256(arg.encode("utf-8")).hexdigest() == key:
                        yield key, arg
                        break


def recover(stage: Path, hashes: set[str]) -> dict[str, str]:
    """Return only requested keys confirmed by their original tool arguments."""
    return dict(_matches(stage, _events(stage, hashes)))


if __name__ == "__main__":
    import sys

    root = Path(sys.argv[1])
    rows = list(_events(root))
    found = list(_matches(root, rows))
    print(f"find events {len(found)}/{len(rows)}, "
          f"unique hashes {len(dict(found))}/{len({r[2] for r in rows})}")
