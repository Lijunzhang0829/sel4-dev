"""Route Proof Library requests without granting a hit any proof credit."""
from contextlib import ExitStack, closing
import fcntl
import json
import os
import re
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

import foundation
import live_facts
from native import atomic, libraries, require, tr
from statements import annotate_scope, statement_body


def arguments(p):
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--fact", action="append", metavar="NAME", help="Resolve each fact independently")
    mode.add_argument("--pattern", help="Search by Isabelle term pattern")
    mode.add_argument("--term", help="Elaborate an Isabelle term")
    mode.add_argument("--local", action="store_true", help="List facts at the end of --context")
    p.add_argument("--context", metavar="FILE", help="Open Isar proof fragment in default Arch context")
    p.add_argument("--prefix", action="append", default=[], metavar="FILE", help="Reusable Isar prefix")
    p.add_argument("--full", action="store_true", help="Show full indexed propositions with --fact")
    p.add_argument("--origin", choices=("all", "generated", "base"), default="all",
                   help="Filter lexical search without choosing a checker")


def lexical(board, a, statement, terms, db, version, explicit_limit, experiment):
    generated, base = [], []
    text = a.query or (statement_body(statement, single=True) if statement is not None else "")
    if a.origin != "base" and (statement or terms(a.query) or a.target or not text):
        generated = board.find(a.query, a.target, a.limit, statement=statement,
                               deps=a.dep, library_ids=a.library, examples=a.examples, experiment=experiment)
        for h in generated:
            h.update(origin="generated", backend="catalog")
    if a.origin != "generated" and db is not None and text.strip():
        base = foundation.search(db, version, text, min(a.limit, 2) if generated else a.limit)
        for h in base:
            if len(h["preview"]) > 220:
                h.update(preview=h["preview"][:220], truncated=True)
    if a.origin == "base":
        require(text.strip() and db is not None, "Base search requires terms and a prepared index")
        require(not (a.dep or a.library or a.examples), "Use --fact for scoped resolution")
    if not generated or not base:
        return generated or base
    # Alternating six positions lost 15/74 historical helper hits. Keep the
    # original ranked window intact unless the caller requests a hard cap.
    if not explicit_limit:
        return generated + base
    if a.limit == 1 and (generated[0]["name"] == text or
                         generated[0].get("statement_match") == "same_tokens"):
        return generated
    n = min(len(base), max(int(bool(base[0].get("exact"))), a.limit // 2))
    return generated[:a.limit-n] + base[:n]


def descriptors(snapshot, a, board, stack):
    """Materialize only explicitly requested published descriptors, once per closure."""
    selected = snapshot[1]
    catalog = {k:v for item in selected.values() for k,v in libraries(item).items()}
    annotate_scope(board.inv, selected, catalog, [], a.target, a.dep, a.library)
    if not a.library:
        return []
    loaded = set()
    if a.dep:
        _, order = board.inv.sources(selected, a.dep)
        loaded.update(k for dep in order for k in libraries(selected[dep]))
    root = Path(stack.enter_context(TemporaryDirectory()))
    paths = []
    for key in dict.fromkeys(a.library):
        if key not in loaded:
            path = root / key
            path.write_text(json.dumps(catalog[key]))
            paths.append(path)
    return paths


def base_lookup(home, environment, name, limit, lookup):
    """Share only negative hints for the immutable base. Never cache providers."""
    if not environment or os.getenv("PM_NEGATIVE_FACT_CACHE", "1") != "1":
        return lookup(name)
    key = tr.fingerprint(["base-miss-v1", os.getenv("CAMPAIGN_ID"), environment,
                          os.getenv("L4V_ARCH"), "S1", name, limit])
    folder = home / "base-misses"
    path = folder / (key + ".json")
    # A per-query lock also coalesces simultaneous lookups in different workers.
    with ExitStack() as stack:
        try:
            folder.mkdir(exist_ok=True)
            lock = stack.enter_context(path.with_suffix(".lock").open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError:
            return lookup(name)
        try:
            record = json.loads(path.read_bytes())
        except (ValueError, OSError):
            record = None
        if (isinstance(record, dict) and record.get("key") == key
                and re.fullmatch("[0-9a-f]{32}", str(record.get("probe", "")))):
            return dict(status="error", backend="negative_cache", hits=[], publishable=False,
                        error=f'PROBE_ERROR Undefined fact: "{name}"', cache_key=key,
                        source_probe_id=record["probe"], negative_cache="hit")
        result = lookup(name)
        if result.get("confirmed_undefined"):
            result.update(cache_key=key, negative_cache="stored")
            try:
                atomic(path, dict(key=key, probe=result["probe_id"]))
            except OSError:
                result["negative_cache"] = "write_failed"
        return result


def _observation(result):
    data = {k:result[k] for k in ("status", "probe_status", "probe_id", "backend", "scope_hash",
                                 "symbol_kind", "confirmed_undefined", "cache_key",
                                 "source_probe_id", "negative_cache") if k in result}
    data.update(hits=len(result["hits"]), goals=len(result.get("goals", [])),
                bindings=len(result.get("bindings", [])))
    if result.get("namespace_alternatives"):
        data["namespace_candidates"] = len(result["namespace_alternatives"])
        data["namespace_ambiguous"] = result["namespace_ambiguous"]
    return data


def find(board, a, statement, terms, experiment=None):
    try:
        with ExitStack() as stack:
            return _find(board, a, statement, terms, stack, experiment)
    except sqlite3.Error as exc:
        raise ValueError(f"Cannot read the frozen foundation index: {exc}") from exc


def _find(board, a, statement, terms, stack, experiment):
    mode = ("fact" if a.fact else "term" if a.term is not None else "pattern" if a.pattern is not None
            else "local" if a.local or a.context is not None else None)
    explicit_limit = a.limit is not None
    a.limit = a.limit if explicit_limit else 6
    require(1 <= a.limit <= 50, "Limit must be 1..50")
    if a.target:
        board.inv.contract(a.target)
    require(not a.full or mode == "fact", "--full requires --fact")
    require(not a.prefix or mode, "--prefix requires a scoped query")
    if mode:
        require(a.origin == "all" and statement is None and not a.examples,
                "Use --statement, --examples and --origin only with lexical search")
        require(not a.query or mode == "local", "Unexpected extra query text")
    if a.fact:
        require(len(a.fact) <= 32 and all(n.strip() for n in a.fact), "Provide 1..32 non-empty names")
        require(len(a.fact) == 1 or a.context != "-", "Use a context file for a batch")
    db = version = None
    if mode in (None, "fact") and a.origin != "generated":
        db, version = foundation.active()
        if db is not None:
            stack.enter_context(closing(db))
    if not mode:
        hits = lexical(board, a, statement, terms, db, version, explicit_limit, experiment)
        return hits, hits, "local_statement" if statement is not None else "query_first", []

    with board.inv.lock():
        snapshot = board.read(), board.inv.selected()
    paths = descriptors(snapshot, a, board, stack)

    def live(value):
        return live_facts.lookup(mode, value, target=a.target, deps=a.dep, library_paths=paths,
                                 prefix_paths=a.prefix, context=a.context, limit=a.limit)

    if mode != "fact":
        result = live(a.term if mode == "term" else a.pattern if mode == "pattern" else a.query)
        return result, result["hits"], mode, [_observation(result)]

    names = {n for n in a.fact if foundation.PLAIN.fullmatch(n)}
    candidates = board.find("", a.target, snapshot=snapshot, exact_names=names, deps=a.dep,
                            library_ids=a.library) if names else []
    for h in candidates:
        h.update(origin="generated", backend="catalog")
    results, hits, observed = [], [], []
    scoped = bool(a.dep or a.library or a.prefix or a.context is not None)
    for name in a.fact:
        offered = [h for h in candidates if h["name"] == name][:a.limit]
        row = foundation.resolve(db, name) if db is not None and name in names else None
        # The Arch projection does not know about shadowing in a proof fragment.
        if scoped or name not in names:
            try:
                result = live(name)
            except ValueError as exc:
                # A malformed attribute must not discard neighboring answers.
                result = dict(status="invalid", backend="parser", hits=[], error=str(exc))
        elif row:
            h = foundation.hit(row, version, name=name)
            if a.full:
                h.update(preview=row["body"], truncated=False)
            result = dict(status="indexed", backend="index", hits=[h])
        else:
            hints = foundation.hints(db, name) if db is not None else {}
            if offered or hints.get("symbol_kind") == "abbreviation" or hints.get("alternatives"):
                # A name suggestion does not establish a fact in the current goal.
                available = any(h["state"] == "selected" and h.get("scope") != "cycle" for h in offered)
                result = dict(status="requires_import" if available else "not_indexed",
                              backend="catalog" if offered else "index", hits=[], **hints)
            else:
                # A new namespace hint must not suppress an exact live answer.
                # Check the current generated catalog and foundation index first.
                result = base_lookup(board.inv.home, version, name, a.limit, live)
                if result["status"] != "finished":
                    result.update(hints)
        if offered:
            result["providers"] = offered
        results.append(dict(name=name, **result))
        hits.extend([*result["hits"], *offered])
        observed.append(dict(_observation(result), name_hash=tr.fingerprint(name)))
    return dict(results=results, publishable=False), hits, mode, observed
