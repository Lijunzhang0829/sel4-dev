"""Pre-check information only. No loading, editing or probing candidate proofs."""
from collections import defaultdict, deque
import re

if __package__:
    from .native import libraries, require
    from .usage_examples import mask_syntax
else:
    from native import libraries, require
    from usage_examples import mask_syntax


NAMED = re.compile(r"(?m)^[ \t]*(?:lemma|theorem|corollary|lemmas)\s+([\w']+)")
PREFIX = re.compile(r"^\s*(?:lemma|theorem|corollary)\b(?:\s+[\w']+\s*(?:\[[^\]]*\]\s*)?:)?")
END = re.compile(r"\b(?:apply|by|proof|using|unfolding|sorry|oops|done)\b|"
                 r"(?m:^[ \t]*(?:lemma|theorem|corollary|lemmas|definition|abbreviation|end|declare)\b)")
TOKEN = re.compile(r"\\<[^>\s]+>|[\w']+|::|==>|=>|[^\s]")


def statement_body(text, *, single=False):
    """Keep quoted terms and their types, drop comments, name and proof commands."""
    code, display = mask_syntax(text, keep_cartouches=True)
    prefix = PREFIX.match(code)
    start = prefix.end() if prefix else 0
    if single:
        require(not NAMED.search(code, start), "Provide one local statement")
    end = END.search(code, start)
    body = display[start:end.start() if end else None].strip()
    if single:
        require(bool(TOKEN.search(body)), "Empty local statement")
    return body


def named_statements(text):
    code, _ = mask_syntax(text, keep_cartouches=True)
    heads = list(NAMED.finditer(code))
    for i, head in enumerate(heads):
        end = heads[i+1].start() if i+1 < len(heads) else len(text)
        yield head[1], text[head.start():end]


def pairs(tokens):
    # Preserve adjacent symbols, single-letter variables and their order.
    return set(zip(tokens, tokens[1:]))


class LocalStatement:
    def __init__(self, text):
        self.text = statement_body(text, single=True)
        self.tokens = TOKEN.findall(self.text)
        self.pairs = pairs(self.tokens)

    def compare(self, body):
        tokens = TOKEN.findall(body)
        if tokens == self.tokens:
            return "same_tokens", 1.0
        other = pairs(tokens)
        shared = len(self.pairs & other)
        return "related", round(shared / len(self.pairs | other), 5) if shared else 0.0


def annotate_scope(inv, selected, catalog, hits, target, deps, explicit_libraries):
    """Annotate a proposed import graph, never assume that the final graph is known."""
    direct = set(deps)
    attached = set(explicit_libraries)
    require(direct <= selected.keys(), "Only selected --dep IDs are allowed")
    require(attached <= catalog.keys(), "Unknown selected --library ID")
    for key in attached:
        require(set(catalog[key]["imports"]) <= direct, "Include library prerequisites as --dep")

    graph = {k: [*v["imports"], *libraries(v)] for k,v in selected.items()}
    graph.update((k,v["imports"]) for k,v in catalog.items())
    reverse = defaultdict(set)
    for k, imports in graph.items():
        for p in imports:
            reverse[p].add(k)
    blocked = {target} if target else set()
    todo = list(blocked)
    while todo:
        for k in reverse[todo.pop()] - blocked:
            blocked.add(k)
            todo.append(k)
    require(not blocked.intersection(direct | attached), "Proposed imports would introduce a cycle")

    paths = {k:[k] for k in sorted(direct | attached)}
    todo = deque(paths)
    while todo:
        k = todo.popleft()
        for p in graph[k]:
            if p not in paths:
                paths[p] = [*paths[k],p]
                todo.append(p)
    for hit in hits:
        key = hit["id"]
        if hit["state"] != "selected":
            hit["scope"] = "unverified"
        elif key in blocked:
            hit["scope"] = "cycle"
        elif key in paths:
            hit["scope"] = "direct" if len(paths[key])==1 else "transitive"
            hit["via"] = paths[key]
        else:
            hit["scope"] = "outside" if paths else "unspecified"
            if key in catalog:
                hit["required_deps"] = sorted(set(catalog[key]["imports"]) - direct)
        if target:
            if key in catalog:
                context = ["context begin interpretation Arch ."] if catalog[key]["arch"] else []
            else:
                context = inv.contract(key)["context"]
            hit["same_outer_context"] = context == inv.contract(target)["context"]
