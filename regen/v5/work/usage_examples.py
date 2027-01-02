"""Bounded syntactic examples from the selected snapshot already used by find.

A name in an accepted command does not establish kernel dependency, necessity
or applicability in the caller's proof. No probes, drafts or run files are read.
"""
from collections import defaultdict
from functools import lru_cache
from graphlib import CycleError, TopologicalSorter
import re

if __package__:
    from .native import digest, encode, libraries
else:
    from native import digest, encode, libraries


_HIDDEN = re.compile(r'\(\*|‹|\\<open>|"(?:[^"\\]|\\.)*"|\x60[^\x60]*\x60', re.S)
_COMMENT = re.compile(r'\(\*|\*\)')
_CARTOUCHE = re.compile(r'‹|›|\\<open>|\\<close>')
_DECL = re.compile(r"(?m)^[ \t]*(?:lemma|theorem|corollary|lemmas)\s+([\w']+)")
_WORD = re.compile(r"(?<![\w'.?])[A-Za-z][\w']*(?:\.[A-Za-z][\w']*)*")
_CALL = set("apply apply_end by proof qed using unfolding from with note supply lemmas".split())
_STOP = set("""lemma theorem corollary definition abbreviation declare done next have hence
    show thus obtain obtains assume assumes shows fix fixes case subgoal let thm print_statement
    find_theorems term value text txt ML""".split())
_BIND = re.compile(r"\s*(?:\[[^\]\n]*\]\s*)?[:=]")
_ASSUMPTION = re.compile(r"\b(?:assumes|defines|and)\s+([\w']+)\s*(?:\[[^\]]*\]\s*)?:")
_TERM = re.compile(r"\b(?:cases|case_tac|induct|rename_tac|where|of|for)\s+(?:[\w?.']+\s+)*$")


def mask_syntax(text, *, keep_cartouches=False):
    """Return code and display text with stable offsets.

    Code masks terms, comments and cartouches. Display retains quoted terms
    and optionally cartouches, while stripping outer comments.
    """
    code, display = [], []
    pos = 0
    while match := _HIDDEN.search(text, pos):
        start, end = match.span()
        block = match[0] in ("(*", "‹", r"\<open>")
        if block:
            nested = _COMMENT if match[0] == "(*" else _CARTOUCHE
            depth = 1
            for delimiter in nested.finditer(text, end):
                depth += 1 if delimiter[0] in ("(*", "‹", r"\<open>") else -1
                end = delimiter.end()
                if depth == 0:
                    break
            else:
                end = len(text)
        blank = re.sub(r"[^\n]+", lambda m: " " * len(m[0]), text[start:end])
        code.extend((text[pos:start], blank))
        hide = match[0] == "(*" or block and not keep_cartouches
        display.extend((text[pos:start], blank if hide else text[start:end]))
        pos = end
    return "".join(code) + text[pos:], "".join(display) + text[pos:]


_FRAGMENT = re.compile(r"(?m)^[ \t]*(?:lemma|theorem|corollary|lemmas|definition|abbreviation)\s+[\w']+")
_BOUNDARY = re.compile(r"(?m)^[ \t]*(?:context|end|locale|declare|interpretation|notation)\b")


def declaration_hashes(text):
    """Keep the original block digest contract for existing artifact receipts."""
    return [record["block"] for record in declaration_records(text)]


def declaration_spans(text):
    """Offsets of complete lexical blocks, shared by excerpts and access receipts."""
    code = mask_syntax(text)[0]
    starts = [m.start() for m in _FRAGMENT.finditer(code)]
    for start, stop in zip(starts, starts[1:] + [len(text)]):
        boundary = _BOUNDARY.search(code, start, stop)
        block = text[start:boundary.start() if boundary else stop].rstrip()
        name = _FRAGMENT.match(code, start).group().split()[-1]
        yield name, start, start+len(block)


def declaration_records(text, *, lower=0, upper=None):
    """No raw draft text or private declaration names in the access log."""
    return [dict(name_hash=digest(name.encode()), block=digest(text[a:b].strip().encode()))
            for name, a, b in declaration_spans(text) if a >= lower and (upper is None or b <= upper)]


def _references(code, wanted, assumptions):
    """Recognize proof commands across line breaks and skip local fact bindings."""
    command = None
    bound = set(assumptions)
    for token in _WORD.finditer(code):
        word = token[0]
        if word in _CALL or word in _STOP:
            command = token if word in _CALL else None
            continue
        qualifier, _, name = word.rpartition(".")
        if name not in wanted:
            continue
        if _BIND.match(code, token.end()):
            bound.add(name)
            continue
        if not command or (not qualifier and name in bound):
            continue
        prefix = code[command.end():token.start()]
        if _TERM.search(prefix) or (command[0] in ("apply", "by", "proof", "qed")
                                   and not prefix.strip(" \t\n(")):
            continue
        yield qualifier, name, token.start(), command.start()


def _excerpt(text, pos, command, start, end):
    # Keep the reference even when a method spans a very long physical line.
    before = text[max(start, pos-220):pos].split("\n")
    after = text[pos:min(end, pos+300)].split("\n")
    prefix = "\n".join(before[-3:])
    if command < pos-len(prefix):
        prefix = text[command:min(command+48, pos-len(prefix))].strip() + " … " + prefix
    return (prefix + "\n".join(after[:3])).strip()


def _sites(body, pending, owners, scope, local_aux):
    if __package__:
        from .native import theory
    else:
        from native import theory
    code, display, heads, assumptions = body
    starts = [0, *(m.start() for m in heads if m.start()), len(code)]
    wanted = {name for _, name in pending}
    previous = set()
    for start, end in zip(starts, starts[1:]):
        for qualifier, name, offset, command in _references(code[start:end], wanted, assumptions):
            candidates = owners[name] & scope
            if qualifier and qualifier != "Arch":
                # A fully qualified name may include a session and an Arch locale.
                source = qualifier.removesuffix(".Arch").split(".")[-1]
                candidates = {p for p in candidates
                              if source == (p if p.startswith("Library_") else theory(p))}
            if len(candidates) != 1 or (local_aux and name not in previous):
                continue
            provider, = candidates
            if (provider, name) not in pending:
                continue
            pos = start + offset
            context = _excerpt(display, pos, start+command, start, end)
            yield (provider, name), code.count("\n", 0, pos)+1, context
            pending.remove((provider, name))
            if not pending:
                return
        # A local auxiliary fact is only available in subsequent proofs.
        if head := _DECL.match(code, start):
            previous.add(head[1])


def usage_examples(inv, selected, hits, limit=1):
    """Copy ranked hits and attach at most three selected call sites per hit."""
    result = [dict(h, examples=[]) if h["state"] == "selected" else dict(h) for h in hits]
    limit = min(limit, 3)
    wanted = {h["name"] for h in result if h["state"] == "selected"}
    if limit <= 0 or not wanted:
        return result

    # Every library is content-addressed and visible only through its consumers.
    entries = dict(selected)
    imports = {}
    for key, item in selected.items():
        if key not in inv.by_id:
            return result
        libs = libraries(item)
        entries.update(libs)
        imports[key] = set(item["imports"]) | libs.keys()
        imports.update((p, set(lib["imports"])) for p, lib in libs.items())
    visible = {}
    try:
        for key in TopologicalSorter(imports).static_order():
            if key not in imports:
                return result
            visible[key] = {key}.union(*(visible[p] for p in imports[key]))
    except CycleError:
        return result

    @lru_cache(None)
    def version(key):
        return digest(encode(entries[key])) if key in selected else key[8:]

    requests = defaultdict(list)
    for hit in result:
        key = hit["id"]
        if hit["state"] == "selected" and key in entries and hit.get("version") == version(key):
            requests[key, hit["name"]].append(hit["examples"])
    if not requests:
        return result

    owners, bodies = defaultdict(set), {}
    for key, item in entries.items():
        if key in selected:
            owners[inv.by_id[key]["name"]].add(key)
        for field in ("proof", "aux"):
            text = item.get(field, "")
            if not any(name in text for name in wanted):
                continue
            code, display = mask_syntax(text)
            heads = list(_DECL.finditer(code)) if field == "aux" else []
            # The frozen main statement is outside the selected proof field.
            assumptions = ()
            if field == "proof":
                statement, _ = mask_syntax(inv.by_id[key].get("statement", ""))
                assumptions = _ASSUMPTION.findall(statement)
            for head in heads:
                owners[head[1]].add(key)
            bodies[key, field] = code, display, heads, assumptions

    # Prefer explicit cross-target imports, then local and inherited uses.
    for relation in ("direct", "local", "transitive"):
        for (consumer, field), body in bodies.items():
            scope = visible[consumer]
            source = {"local": {consumer}, "direct": imports[consumer],
                      "transitive": scope - imports[consumer] - {consumer}}[relation]
            pending = {pair for pair, rows in requests.items() if pair[0] in source and len(rows[0]) < limit}
            if relation == "local" and consumer in selected:
                pending.discard((consumer, inv.by_id[consumer]["name"]))
            if not pending:
                continue
            local_aux = relation == "local" and field == "aux"
            for pair, line, context in _sites(body, pending, owners, scope, local_aux):
                for rows in requests[pair]:
                    rows.append(dict(consumer=consumer, version=version(consumer), relation=relation,
                                     field=field, line=line, context=context, evidence="selected_syntax"))
    return result
