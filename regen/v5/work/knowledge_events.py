"""Validate explicit Proof Library receipts across attempts on one thread."""
import hashlib
import json
import re

if __package__:
    from .native import atomic, require, tr
else:
    from native import atomic, require, tr


def save_receipt(home, event_id, target, hits):
    """A bounded projection for fast decision validation, never proof evidence."""
    folder = home / "retrieval-receipts"
    folder.mkdir(exist_ok=True)
    meta = tr.identity()
    atomic(folder / (event_id + ".json"), dict(
        campaign=meta["campaign_id"], thread=meta["thread_id"], agent=meta["agent_id"],
        attempt=meta["attempt_id"], target=target, retrieval_id=event_id,
        hits=[{k:h.get(k) for k in ("id", "name", "origin", "hit_id", "version", "state")} for h in hits]))


def receipt_version(home, event_id, target, provider, hit_id, name, version, *, source_target=None):
    """Only a stable thread identity can carry a hit between attempts."""
    require(re.fullmatch("[0-9a-f]{32}", event_id), "Invalid retrieval_id")
    path = home / "retrieval-receipts" / (event_id + ".json")
    require(path.is_file() and not path.is_symlink(), "No such find --receipt")
    record = json.loads(path.read_bytes())
    meta = tr.identity()
    same_thread = meta["thread_id"] and record["thread"] == meta["thread_id"]
    same_attempt = (not meta["thread_id"] and not record["thread"] and meta["agent_id"]
                    and record["agent"] == meta["agent_id"] and record["attempt"] == meta["attempt_id"])
    cross = source_target is not None
    if cross:
        require(source_target and source_target != target and same_thread and meta["agent_id"]
                and record["agent"] == meta["agent_id"] and record["attempt"] and meta["attempt_id"],
                "Cross-target retrieval requires distinct targets and the same named agent and thread")
    require(record["campaign"] == meta["campaign_id"] and record["target"] == (source_target or target)
            and record["retrieval_id"] == event_id and (same_thread or same_attempt),
            "Retrieval belongs to a different campaign, thread or target")
    for hit in record["hits"]:
        expected = hit["id"] if hit["origin"] == "generated" else "-"
        if expected == provider and hit["hit_id"] == hit_id and hit["name"] == name:
            if cross:
                require(hit["origin"] == "generated" and hit.get("state") == "selected"
                        and version and version == hit["version"],
                        "Cross-target reuse requires the same selected generated version")
            require(version is None or hit["version"] == version, "Retrieval version mismatch")
            if record["attempt"] != meta["attempt_id"]:
                require(record["attempt"] and hit["version"], "Earlier attempt or version missing")
            return hit["version"]
    raise ValueError("No matching hit in this retrieval")


_QUERY_WORD = re.compile(r"[A-Za-z][\w']*(?:\.[A-Za-z][\w']*)*")


def access(route, **metadata):
    """Use the containing event's identity and ID. Do not append a second receipt."""
    return dict(schema=1, route=route, **metadata)


def search_access(args, statement, mode, hits):
    """Describe inputs even on a miss. Avoid persisting queries, statements or local context."""
    expressions = [args.query, statement, args.term, args.pattern, *(args.fact or [])]
    words = {word for expr in expressions if expr for word in _QUERY_WORD.findall(expr)}
    names = words | {word.rsplit(".", 1)[-1] for word in words}
    for hit in hits:
        visible = [hit.get("name"), hit.get("canonical")]
        if mode == "fact":
            intent = "known_name"
        elif any(n and n in names for n in visible):
            intent = "known_name"
        elif mode in ("query_first", "local_statement", "pattern"):
            intent = "search"
        else:
            intent = "scoped_query"
        hit["query_intent"] = intent
    return access("find", mode=mode, input_names=sorted(hashlib.sha256(n.encode()).hexdigest() for n in names))


def body_access(route, text, main=None):
    if __package__:
        from .usage_examples import declaration_records
    else:
        from usage_examples import declaration_records
    return access(route, declarations=declaration_records(text), main=main)


def aux_excerpt(text, declaration, lines):
    """Log only complete blocks in the original aux, never a truncated proof."""
    if __package__:
        from .usage_examples import declaration_spans, declaration_records
    else:
        from usage_examples import declaration_spans, declaration_records
    if declaration is not None:
        matches = [(a,b) for name,a,b in declaration_spans(text) if name == declaration]
        require(len(matches) == 1, "Expected one auxiliary declaration, use --aux-lines to disambiguate")
        lower, upper = matches[0]
    else:
        require(re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*",lines), "Expected --aux-lines FIRST:LAST")
        first, last = map(int,lines.split(":"))
        rows = text.splitlines(keepends=True)
        require(first <= last <= len(rows), "Auxiliary range out of bounds")
        lower = sum(map(len,rows[:first-1]))
        upper = lower + sum(map(len,rows[first-1:last]))
    shown = text[lower:upper]
    return (shown if shown.endswith("\n") else shown+"\n").encode(), access(
        "show", excerpt=True, main=None, declarations=declaration_records(text,lower=lower,upper=upper))
