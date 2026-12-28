"""Bounded hints from one completed proof probe and the read-only Arch index."""
import re

from regen.v5.work import foundation
from regen.v5.work.usage_examples import mask_syntax


_WORD = re.compile(r"(?<![\w'.?])[A-Za-z][\w']*(?:\.[A-Za-z][\w']*)*")
_ESCAPE = re.compile(r"\\<[^>\s]+>")
_GOAL = re.compile(r"^goal \([1-9]\d* subgoals?\):\n(?= *1\. )", re.M)
_LOCATION = re.compile(r'^At command "([^"]+)" \(line (\d{1,8}) of "input"\)$', re.M)
_MISSING = re.compile(r'^Undefined fact: "([^"]+)"')
_BOUNDARY = re.compile(
    r"(?<![\w'.?])(?:lemma|theorem|corollary|lemmas|definition|abbreviation|context|"
    r"end|declare|locale|interpretation|thm|find_theorems|term|value|print_state|"
    r"print_statement|text|txt|ML|oops|sorry|\.\.?|\{|\}|"
    r"apply|apply_end|by|proof|qed|using|unfolding|from|with|note|supply|"
    r"done|prefer|defer|subgoal|next|then|also|finally|moreover|ultimately|case|fix|assume|"
    r"presume|have|show|thus|hence|obtain|let|define|consider|including|include|interpret)(?![\w'.:])")
_DECLARATIONS = {"lemma", "theorem", "corollary"}
_RESET = {"lemmas", "definition", "abbreviation", "context", "end", "locale", "oops", "sorry"}
_QUERIES = {"thm", "find_theorems", "term", "value", "print_state", "print_statement"}


def _source(body, line, name):
    """Find the enclosing statement and a unique command at Isabelle's body line."""
    code, display = mask_syntax(body, keep_cartouches=True)
    if line:
        lines = code.split("\n")
        if line > len(lines):
            return "", ""
        start = sum(len(s) + 1 for s in lines[:line-1])
        stop = start + len(lines[line-1])
    else:
        start = stop = len(code)

    def excerpt(match, size):
        following = _BOUNDARY.search(code, match.end())
        return display[match.start():following.start() if following else None].strip()[:size]

    matches = [m for m in _BOUNDARY.finditer(code, start, stop) if m[0] == name]
    command = ""
    if len(matches) == 1:
        command = excerpt(matches[0], 512)
        stop = matches[0].end()
    header = None
    for m in _BOUNDARY.finditer(code, 0, stop):
        if m[0] in _DECLARATIONS:
            header = m
        elif m[0] in _RESET:
            header = None
    return command, excerpt(header, 1024) if header else ""


def _words(text):
    for match in _WORD.finditer(_ESCAPE.sub(" ", text)):
        if len(match[0]) <= 128:
            yield match[0]


def analyze(meta, status, body, diagnostic):
    """Use the last input segment only. No earlier requests or proof files are read."""
    signal = dict(kind="ignored", goal="", command="", error="", local="", line=0,
                  symbols=[], missing="", seen=[], actionable=False)
    if (meta.get("event_type", "probe_finished") != "probe_finished" or
            meta.get("probe_purpose") not in ("proof", "helper") or
            body.startswith("PM_QUERY_V1 ")):
        return signal
    if status == "timeout" or meta.get("ml_timeout") or meta.get("timeout_stage"):
        return dict(signal, kind="timeout")
    if status not in ("error", "partial"):
        return signal
    active = meta.get("active_command") or {}
    if meta.get("body_started") is False or active.get("stage") == "prefix":
        return dict(signal, kind="prefix_error")

    observed = "\n" + diagnostic
    if meta.get("probe_id"):
        observed, done, _ = observed.partition("\nPROBE_DONE " + meta["probe_id"] + "\n")
        if not done:
            return dict(signal, kind="incomplete")
    if status == "error":
        _, marker, text = observed.rpartition("\nPROBE_ERROR ")
        if not marker:
            return dict(signal, kind="incomplete")
        if text.startswith("Timeout"):
            return dict(signal, kind="timeout")
        name, line = active.get("name"), active.get("line")
        if location := _LOCATION.search(text):
            name, line = location[1], int(location[2])
            text = text[:location.start()]
        if name in _QUERIES:
            return signal
        if line:
            signal["line"] = line
            signal["command"], signal["local"] = _source(body, line, name)
        head, _, rest = text.partition("\n")
        head = re.sub(r' \(line \d+ of "[^"]+"\)', "", head).rstrip(":,")
        if head.startswith("exception THM "):
            head += "\n" + rest.partition("\n")[0]
        if "\ngoal:\nNo subgoals!" in text:
            head += "\nNo subgoals!"
        signal.update(kind=status, error=head[:256])
        missing = _MISSING.match(head)
        if missing and len(missing[1]) <= 128 and _WORD.fullmatch(missing[1]):
            signal.update(kind="undefined_fact", missing=missing[1])
    else:
        # Earlier print_state commands are not the final proof state.
        signal["kind"] = status
        _, _, text = observed.rpartition("\nproof (")
        _, signal["local"] = _source(body, 0, "")

    if goal := _GOAL.search(text):
        signal["goal"] = text[goal.start():].rstrip()[:2048]
        stems = dict.fromkeys(w for w in _words(text[goal.end():]) if len(w) >= 3)
        signal["symbols"] = list(stems)[:64]
    signal["actionable"] = bool(signal["goal"] or signal["missing"])
    if signal["actionable"]:
        # Prefer aliases of the actual goal definitions, even in long proofs
        # with hundreds of earlier, unrelated unfoldings.
        words = dict.fromkeys(_words(body + observed))
        tails = {s.rpartition(".")[2] + "_def" for s in signal["symbols"]}
        signal["seen"] = sorted(words, key=lambda w: (w.rpartition(".")[2] not in tails,
                                                      not w.endswith("_def")))[:128]
    return signal


def _suggestions(signal, db):
    missing = signal["missing"]
    if missing:
        yield missing, "undefined_fact", missing, {}
        hints = foundation.hints(db, missing)
        for name in hints.get("namespace_alternatives", ()):
            yield name, "namespace_alternative", missing, dict(
                name=name, namespace_ambiguous=hints["namespace_ambiguous"], publishable=False)
        for name in hints["alternatives"]:
            yield name, "related_fact", missing, {}
    for stem in signal["symbols"]:
        yield stem + "_def", "goal_definition", stem, {}


def base_hits(signal, db, version, limit, *, namespace_hints=False):
    """Resolve exact fact spellings, coalescing aliases by their indexed binding."""
    if db is None or limit <= 0 or not signal["actionable"]:
        return []
    seen = set(signal["seen"]) - {signal["missing"]}
    hits, visited = [], set()
    for name, reason, symbol, extra in _suggestions(signal, db):
        if reason == "namespace_alternative" and not namespace_hints:
            continue
        row = foundation.resolve(db, name)
        if not row or row["id"] in visited or row["canonical"].startswith("HOL."):
            continue
        visited.add(row["id"])
        aliases = db.execute("SELECT name FROM aliases WHERE entry=? AND kind='fact'", (row["id"],))
        if any(alias in seen for alias, in aliases):
            continue
        hits.append(dict(foundation.hit(row, version), reason=reason, symbol=symbol, **extra))
        if len(hits) == limit:
            break
    return hits
