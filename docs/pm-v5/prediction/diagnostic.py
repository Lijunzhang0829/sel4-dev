"""Visible feedback at a proof/helper probe's completion in reuse-001.

Only read this request and its diagnostic. The caller supplies the decoded
last segment, including the statement and any context inserted by probe.
"""
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from substitution.history import COMMAND, FAIL, RUN, mask_syntax, read_probe, require

ROOT = HERE.parents[2] / "reports" / RUN
GOAL = re.compile(r"^goal \([1-9]\d* subgoals?\):\n(?= *1\. )", re.M)
ERROR = re.compile(r"^PROBE_ERROR ", re.M)
POSITION = re.compile(r' \(line \d+ of "[^"]+"\)')
# Stop a method before the next proof command, declaration, or query. Search
# masked source so comments, quoted terms and cartouches cannot supply a match.
BOUNDARY = re.compile(
    COMMAND.pattern +
    r"|(?<![\w'.?])(?:lemma|theorem|corollary|lemmas|definition|abbreviation|context|"
    r"end|declare|locale|interpretation|thm|find_theorems|term|value|print_state|"
    r"print_statement|text|txt|ML|oops|sorry|\.\.?|\{|\})(?![\w'.:])")


def _command(source, name, line):
    """Use the At command location, which may precede the error's own line."""
    if name == "<malformed>":
        return ""
    code, display = mask_syntax(source, keep_cartouches=True)
    lines = code.split("\n")
    require(1 <= line <= len(lines), "Command outside probe segment")
    start = sum(len(s) + 1 for s in lines[:line-1])
    end = start + len(lines[line-1])
    matches = [m for m in BOUNDARY.finditer(code, start, end) if m[0] == name]
    if len(matches) != 1:
        return ""
    match, = matches
    following = BOUNDARY.search(code, match.end())
    return display[match.start():following.start() if following else None].strip()


def _prefix(event):
    # probe.ML emits "miss" immediately before evaluating the segment. Its
    # count includes the body, so count 1 addresses the last prefix segment.
    count, action = event["cache"][-1]
    folder = ROOT / "work/state" / event["lane"] / event["probe_id"]
    parts = (folder / "input").read_bytes()[34:].decode().split("\1")[:-1]
    require(action == "miss" and 1 <= int(count) <= len(parts), "Unlocated prefix")
    return parts[-int(count)]


def _error(text):
    # Isabelle may follow the headline with a dump of the arguments, current
    # facts or proof state. Only retain the reason, including THM's short code.
    head, _, rest = text.partition("\n")
    head = POSITION.sub("", head).rstrip(":,")
    if head.startswith("Timeout after "):
        return "Timeout"
    if head.startswith("exception THM "):
        head += "\n" + rest.partition("\n")[0]
    if "\ngoal:\nNo subgoals!" in text:
        head += "\nNo subgoals!"
    return head


def extract(event, body):
    """Return goal, command, error and kind as strings and a 1-based body line.

    Missing signals are empty. The line is zero for prefix failures and absent
    positions. Only a unique named command on the indicated line is returned.
    A partial probe has a proof state and no failed command.
    """
    result = dict(goal="", command="", error="", kind="", line=0)
    if (event["event_type"] != "probe_finished" or
            event["probe_purpose"] not in ("proof", "helper") or
            event["status"] not in ("error", "partial")):
        return result
    archived, log = read_probe(ROOT, event)
    require(body == archived, "Wrong probe body")
    done = "PROBE_DONE " + event["probe_id"]
    text, marker, _ = log.partition("\n" + done + "\n")
    require(marker, "Incomplete probe output")
    if event["status"] == "error":
        prefix = not event["body_started"]
        result["kind"] = "prefix_error" if prefix else "error"
        failure = ERROR.search(text)
        require(failure, "Missing error marker")
        text = text[failure.end():]
        location = FAIL.search(text)
        if location:
            line = int(location[2])
            result["line"] = 0 if prefix else line
            result["command"] = _command(_prefix(event) if prefix else body, location[1], line)
            text = text[:location.start()]
        result["error"] = _error(text)
    else:
        result["kind"] = "partial"
        # Earlier print_state calls and prefix warnings are not the final state.
        text = text.rpartition("\nproof (")[2]
    goal = GOAL.search(text)
    if goal:
        result["goal"] = text[goal.start():].rstrip()
    return result
