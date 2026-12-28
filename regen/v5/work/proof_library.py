"""Route Proof Library requests without granting a hit any proof credit."""
from contextlib import ExitStack, closing
import json
from pathlib import Path
import sqlite3
import time
from tempfile import TemporaryDirectory

import foundation
import knowledge_events
import live_facts
from native import libraries, require, tr
from statements import annotate_scope, statement_body


def arguments(p):
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--fact", action="append", metavar="NAME", help="Resolve each fact independently")
    mode.add_argument("--pattern", help="Search by Isabelle term pattern")
    mode.add_argument("--term", help="Elaborate an Isabelle term")
    mode.add_argument("--local", action="store_true", help="List facts at the end of --context")
    mode.add_argument("--from-probe", metavar="PROBE_ID", help="Use one recorded proof diagnostic, default 4 results")
    p.add_argument("--intent", choices=("auto", "discover", "reuse"), default="auto",
                   help="Rank selected helpers with --target. discover ignores earlier retrievals")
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
                               deps=a.dep, library_ids=a.library, examples=a.examples, experiment=experiment,
                               intent=a.intent)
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


def from_probe(board, a, stack, experiment):
    """Local index queries only. Never launch a second Probe for a suggestion."""
    import knowledge_demand
    start = time.monotonic()
    row, signal = knowledge_events.load(board.inv, a.from_probe, a.target)
    a.target = row["logical_target"]
    experiment.update(demand_id=row["demand_id"], source_probe_id=row["probe_id"],
                      signal_hash=row["signal_hash"])
    base, generated = [], []
    status, version = "not_actionable", None
    if signal["actionable"]:
        status = "not_requested" if a.origin == "generated" else "outside_arch"
        if a.origin != "generated" and row["arch"]:
            db, version = foundation.active()
            if db is not None:
                status = "indexed"
                stack.enter_context(closing(db))
                base = knowledge_demand.base_hits(signal, db, version, a.limit)
                for hit in base:
                    if len(hit["preview"]) > 220:
                        hit.update(preview=hit["preview"][:220], truncated=True)
            else:
                status = "index_unavailable"
        if a.origin != "base":
            generated = board.find(signal["missing"], a.target, a.limit, verified=True,
                                   signal=signal, intent=a.intent, experiment=experiment)
            for h in generated:
                h.update(origin="generated", backend="catalog")
    # A missing name with an exact provider wins over related definitions.
    direct = bool(generated and generated[0]["name"] == signal["missing"].split(".")[-1])
    n = min(len(base), max(int(not direct), a.limit // 2, a.limit - len(generated)))
    hits = (generated[:a.limit-n] + base[:n] if direct else base[:n] + generated[:a.limit-n])
    report = experiment.setdefault("_ranking", dict(policy=knowledge_events.rank_mode(), intent=a.intent,
                                                     status=status, changed=False))
    report.update(base_status=status, base_version=version, base_candidates=len(base),
                  lookup_ms=round((time.monotonic()-start)*1000, 3))
    return hits, hits, "from_probe", []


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


def _observation(result):
    data = {k:result[k] for k in ("status", "probe_status", "probe_id", "backend", "scope_hash",
                                 "symbol_kind") if k in result}
    data.update(hits=len(result["hits"]), goals=len(result.get("goals", [])),
                bindings=len(result.get("bindings", [])))
    return data


def find(board, a, statement, terms, experiment=None):
    try:
        with ExitStack() as stack:
            return _find(board, a, statement, terms, stack, experiment)
    except sqlite3.Error as exc:
        raise ValueError(f"Cannot read the frozen foundation index: {exc}") from exc


def _find(board, a, statement, terms, stack, experiment):
    if a.from_probe is not None:
        require(not (a.query or statement is not None or a.context is not None or a.dep or a.library
                     or a.examples or a.prefix or a.full), "Use --from-probe with target, intent, origin or limit only")
        a.limit = 4 if a.limit is None else a.limit
        require(1 <= a.limit <= 50, "Limit must be 1..50")
        return from_probe(board, a, stack, experiment if experiment is not None else {})
    mode = ("fact" if a.fact else "term" if a.term is not None else "pattern" if a.pattern is not None
            else "local" if a.local or a.context is not None else None)
    explicit_limit = a.limit is not None
    a.limit = a.limit if explicit_limit else 6
    require(1 <= a.limit <= 50, "Limit must be 1..50")
    if a.target:
        board.inv.contract(a.target)
    require(a.intent == "auto" or (a.target and not mode and statement is None and
            not a.dep and not a.library and a.origin != "base"),
            "--intent requires a targeted helper search or --from-probe")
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
                # A static miss can also be an alias the exporter did not enumerate.
                result = live(name)
                result.update(hints)
        if offered:
            result["providers"] = offered
        results.append(dict(name=name, **result))
        hits.extend([*result["hits"], *offered])
        observed.append(dict(_observation(result), name_hash=tr.fingerprint(name)))
    return dict(results=results, publishable=False), hits, mode, observed
