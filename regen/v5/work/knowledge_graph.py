"""Rank published auxiliary facts within the lexical slots of one find request.

Only the supplied selection is authoritative. The cache contains statement
features and syntactic citation edges, never proof bodies or probe text.
"""
from collections import Counter, defaultdict
from graphlib import CycleError, TopologicalSorter
from heapq import nlargest
import json
from math import log, sqrt
import re

if __package__:
    from .native import atomic, digest, encode, libraries, theory, tr
    from .statements import named_statements, statement_body
    from .usage_examples import _ASSUMPTION, _CARTOUCHE, _DECL, _references, mask_syntax
else:
    from native import atomic, digest, encode, libraries, theory, tr
    from statements import named_statements, statement_body
    from usage_examples import _ASSUMPTION, _CARTOUCHE, _DECL, _references, mask_syntax


_TOKEN = re.compile(r"\\<[^>]*>|[a-zA-Z][a-zA-Z0-9_']*")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_STOP = set("""and by is for or where if else in of it on at to using apply shows assumes lemma
    fixes obtains that unfolding case goal subgoal goals proof theorem have then corres lambda
    rule simp add def true false return top qed begin end""".split())
_METHOD = re.compile(r"\b(?:all|solves|use\b[^\n]*\bin)\s*$")
_SCHEMA = 2


def _features(text):
    words = set()
    for word in _TOKEN.findall(text):
        if word.startswith("\\"):
            continue
        word = word.strip("'")
        if len(word) < 2 or word.lower() in _STOP:
            continue
        words.add(word.lower())
        words.update(w for w in _CAMEL.sub("_", word).lower().split("_")
                     if len(w) > 2 and w not in _STOP)
    return words


def _method_code(text, remaining=8):
    """Retain method bodies of all, solves and use … in, but no quoted terms."""
    code, display = mask_syntax(text, keep_cartouches=True)
    if not remaining:
        return code
    depth, start = 0, None
    for mark in _CARTOUCHE.finditer(display):
        if mark[0] in ("‹", r"\<open>"):
            if depth == 0 and _METHOD.search(code[max(0, mark.start() - 256):mark.start()]):
                start = mark.end()
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0 and start is not None:
                inner = _method_code(display[start:mark.start()], remaining - 1)
                code = code[:start] + inner + code[mark.start():]
                start = None
    return code


def _project(item, contract, visible, owners):
    """Resolve unambiguous references against already processed imports only."""
    code = _method_code(item["aux"])
    names = Counter(_DECL.findall(code))
    if contract:
        names[contract["name"]] += 1
    docs = [[name, sorted(_features(name + " " + statement_body(text)))]
            for name, text in named_statements(item["aux"]) if names[name] == 1]
    # Separate auxiliary declarations so local bindings do not shadow the next proof.
    starts = [0, *(m.start() for m in _DECL.finditer(code) if m.start()), len(code)]
    parts = [(code[a:b], ()) for a, b in zip(starts, starts[1:])]
    if contract:
        assumptions = _ASSUMPTION.findall(mask_syntax(contract["statement"])[0])
        parts.append((_method_code(item["proof"]), assumptions))
    cited = set()
    for part, assumptions in parts:
        for qualifier, name, *_ in _references(part, owners, assumptions):
            choices = owners[name] & visible
            if qualifier and qualifier != "Arch":
                source = qualifier.removesuffix(".Arch").split(".")[-1]
                choices = {p for p in choices if source == (p if p.startswith("Library_") else theory(p))}
            elif name in names:
                continue
            if len(choices) == 1:
                cited.add((next(iter(choices)), name))
    task = sorted(_features(contract["statement"])) if contract else []
    return dict(names=sorted(names), docs=docs, cited=sorted(cited), task=task)


def _read(path):
    try:
        data = json.loads(path.read_bytes())
        if (data["schema"] == _SCHEMA and isinstance(data["nodes"], dict)
                and data["checksum"] == tr.fingerprint(data["nodes"])):
            return data["nodes"]
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {}


class Graph:
    """Derived from a single closed snapshot, without the inventory lock."""

    def __init__(self, inv, selected):
        entries = dict(selected)
        imports = {}
        for key, item in selected.items():
            libs = libraries(item)
            entries.update(libs)
            imports[key] = set(item["imports"]) | libs.keys()
            imports.update((p, set(lib["imports"])) for p, lib in libs.items())
        self.imports = imports
        self.versions = {p: digest(encode(v)) if p in selected else p[8:] for p, v in entries.items()}
        if any(p not in entries for deps in imports.values() for p in deps):
            raise ValueError("Incomplete selection")
        path = inv.home / "knowledge-graph.json"
        cached = _read(path)
        nodes, owners, self.closure = {}, defaultdict(set), {}
        refreshed = 0
        for p in TopologicalSorter(imports).static_order():
            deps = imports[p]
            visible = self.closure[p] = deps.union(*(self.closure[d] for d in deps))
            contract = inv.by_id[p] if p in selected else None
            # Rechecking an unchanged consumer against a replacement can
            # change the resolution of a name anywhere in its import closure.
            binding = tr.fingerprint([self.versions[p], contract,
                                      [(d, nodes[d]["binding"]) for d in sorted(deps)]])
            node = cached.get(p)
            if not node or node["binding"] != binding:
                node = _project(entries[p], contract, visible, owners)
                node["binding"] = binding
                refreshed += 1
            nodes[p] = node
            for name in node["names"]:
                owners[name].add(p)
        if refreshed or cached.keys() != nodes.keys():
            # Concurrent readers see a complete projection. Even if an older
            # snapshot finishes last, the binding check above still applies.
            try:
                atomic(path, dict(schema=_SCHEMA, nodes=nodes, checksum=tr.fingerprint(nodes)))
            except OSError:
                pass  # Disposable acceleration only.
        self.docs = {(p, n): words for p in sorted(nodes) for n, words in nodes[p]["docs"]}
        self.sources = {p: [(p, n) for n, _ in node["docs"]] for p, node in nodes.items()}
        self.cited = {p: [(q, n) for q, n in nodes[p]["cited"] if (q, n) in self.docs]
                      for p in selected}
        self.tasks = {p: set(nodes[p]["task"]) for p in selected}
        self.stats = dict(providers=len(nodes), helpers=len(self.docs), refreshed=refreshed,
                          imports=sum(map(len, imports.values())),
                          citations=sum(map(len, self.cited.values())),
                          snapshot_hash=tr.fingerprint(self.versions))

    def votes(self, target, terms, scope):
        neighbors = []
        for other, words in self.tasks.items():
            if target == other or target in self.closure[other]:
                continue
            shared = len(terms & words)
            if shared:
                neighbors.append((shared / sqrt(len(terms) * len(words)), other))
        result = defaultdict(float)
        for similarity, other in nlargest(8, neighbors):
            for key in self.sources[other]:
                result[key] += .35 * similarity
            for p in sorted(self.imports[other]):
                for key in self.sources[p]:
                    result[key] += .15 * similarity
            for key in self.cited[other]:
                result[key] += similarity
        for p in sorted(set(scope)):
            for key in self.sources.get(p, ()):
                result[key] += .5
        return result

    def scores(self, target, terms, signal, exposed):
        """Normalize each channel over all eligible facts before lexical filtering."""
        allowed = [k for k in self.docs if k[0] != target and target not in self.closure[k[0]]]
        count = Counter(w for words in self.docs.values() for w in words)
        weights = {w: (1 + log((1 + len(self.docs)) / (1 + n))) ** 2 for w, n in count.items()}

        def length(words):
            return sqrt(sum(weights.get(w, 0) for w in words)) or 1.

        norms = {k: length(self.docs[k]) for k in allowed}

        def similarity(query):
            if not query:
                return {}
            norm = length(sorted(query))
            return {k: sum(weights[w] for w in self.docs[k] if w in query) / (norm * norms[k])
                    for k in allowed}

        channels = dict(T=(1., similarity(terms)),
                        R=(.75, self.votes(target, terms, signal.get("scope", ()))),
                        L=(1., similarity(_features(signal.get("local", "")))),
                        G=(1., similarity(_features(signal.get("goal", "")))),
                        C=(.65, similarity(_features(signal.get("command", "") + " " + signal.get("error", "")))))
        scores = {k: {} for k in allowed}
        for label, (weight, values) in channels.items():
            peak = max((values.get(k, 0.) for k in allowed), default=0.)
            for k in allowed:
                scores[k][label] = values.get(k, 0.) * weight / (peak or 1.)
        for (p, name), row in scores.items():
            row["E"] = .5 if (p, name, self.versions[p]) in exposed else 0.
            row["score"] = sum(row.values())
        return scores


def rerank(inv, selected, target, hits, limit, intent, signal=None, *, exposed=(), query=""):
    """Return the full reordered pool and bounded metadata for its visible prefix."""
    if intent not in ("auto", "discover", "reuse"):
        raise ValueError("Expected auto, discover or reuse")
    result = list(hits)
    report = dict(intent=intent, candidates=0, changed=0, hits=[])
    if not target:
        return result, report
    try:
        graph = Graph(inv, selected)
    except (CycleError, KeyError, ValueError):
        report["fallback"] = "invalid_selection"
        return result, report
    report["graph"] = graph.stats
    exposed = set() if intent == "discover" else set(exposed)
    signal = signal or {}
    if versions := signal.get("scope_versions"):
        # Even an unchanged root can depend on a replaced provider. A partial
        # version match is insufficient to assume the old closure is loaded.
        compatible = all(graph.versions.get(p) == v for p, v in versions.items())
        signal = dict(signal, scope=list(versions) if compatible else [])
        report["graph"]["probe_scope"] = "compatible" if compatible else "changed"
    scores = graph.scores(target, _features(inv.by_id[target]["statement"]), signal, exposed)
    positives = (k for k, row in scores.items() if row["score"] > 0)
    best = nlargest(8, positives, key=lambda k: scores[k]["score"])
    priority = {key: rank for rank, key in enumerate(best)}
    # A quoted or commented declaration may duplicate a lexical hit. Freeze
    # ambiguous slots rather than promote a duplicate into the visible page.
    keys = [(h["id"], h["name"]) for h in hits]
    counts = Counter(keys)
    groups = defaultdict(list)
    eligible = set()
    exact = query.strip().split(".")[-1]
    for i, (key, hit) in enumerate(zip(keys, hits)):
        if (hit["state"] != "selected" or key not in scores or counts[key] != 1
                or hit.get("version") != graph.versions[key[0]] or hit.get("scope") == "cycle"):
            continue
        eligible.add(i)
        if key[1] != exact:
            groups[hit["query_score"]].append(i)
    order = list(range(len(hits)))
    for slots in groups.values():
        ranked = sorted(slots, key=lambda i: priority.get(keys[i], len(best)))
        for dest, source in zip(slots, ranked):
            order[dest] = source
            result[dest] = hits[source]
    report["candidates"] = len(eligible)
    for dest, source in enumerate(order[:min(limit, 50)]):
        if source not in eligible:
            continue
        p, name = keys[source]
        report["changed"] += int(dest != source)
        report["hits"].append(dict(provider=p, name=name, version=graph.versions[p],
                                   query_score=hits[source]["query_score"],
                                   old_position=source + 1, new_position=dest + 1,
                                   **{k: round(v, 6) for k, v in scores[p, name].items()}))
    return result, report
