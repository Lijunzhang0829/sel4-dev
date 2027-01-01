"""Offline definition-only lexical prior. No proof files, traces or labels as inputs."""
from collections import Counter, defaultdict
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import re

ARCHES = ('ARM', 'ARM_HYP', 'AARCH64', 'RISCV64', 'X64')
STOP = set("""corres corres_underlying state_relation cstate_relation invs valid_state valid_objs
pspace_aligned pspace_distinct sym_refs cap_relation obj_relation cte_relation return returnOk
throwError liftE bind bindE when whenE unless unlessE gets modify assert fail select stateAssert
without_preemption mapM mapM_x""".split())
IDENT = re.compile(r"[A-Za-z][A-Za-z_0-9']*")
COMMANDS = {'definition', 'abbreviation', 'fun', 'primrec', 'function', 'defs'}
EQUATION = re.compile(r"""^\s*([A-Za-z][A-Za-z_0-9']*)(?![A-Za-z_0-9'])(.*?)(?:\\<equiv>|≡|(?<![:<>=])=(?![=>]))(.*)$""", re.S)
TOKEN = re.compile(r'\(\*|\*\)|\\<open>|\\<close>|‹|›|"(?:\\.|[^"\\])*"|[A-Za-z][\w\']*|\S')


def equations(text):
    """Accept quoted equations of named commands only. Skip nested comments and cartouches."""
    proof = 0
    command = None
    pos = 0
    while token := TOKEN.search(text, pos):
        word = token[0]
        pos = token.end()
        if word in ('(*', r'\<open>', '‹'):
            comment = word == '(*'
            delimiters = re.compile(r'\(\*|\*\)' if comment else r'\\<open>|\\<close>|‹|›')
            depth = 1
            while depth:
                mark = delimiters.search(text, pos)
                if not mark:
                    raise ValueError('Unclosed comment or cartouche')
                depth += 1 if mark[0] in ('(*', r'\<open>', '‹') else -1
                pos = mark.end()
            continue
        if word == 'proof':
            proof += 1
        if word in ('qed', 'oops', 'sorry'):
            proof = max(0, proof-1)
        if proof or word in ('qed','oops','sorry'):
            command = None
            continue
        if word in COMMANDS:
            command = word
            continue
        if not command:
            continue
        if word.startswith('"'):
            eq = EQUATION.match(word[1:-1])
            if eq and '::' not in eq[2]:
                name, args, rhs = eq.groups()
                # Lower-case argument binders shadow any identically named global.
                bound = {s for s in IDENT.findall(args) if s[0].islower()}
                yield name, set(IDENT.findall(re.sub(r'\\<[^>]+>', ' ', rhs))) - bound - {name}
                if command in ('definition','abbreviation'):
                    command = None
        elif word[0].isalpha() and word not in ('where','and','in','nonexhaustive','sequential',
                                                  'domintros','overloaded','unchecked'):
            # New outer commands close the declaration even on the same line.
            if word in ('lemma','lemmas','theorem','corollary','proposition','by','apply','done',
                        'termination','declare','text','text_raw','section','subsection','end',
                        'context','locale','interpretation','instance','instantiation','datatype',
                        'record','type_synonym','notation','syntax','translations','consts',
                        'ML','setup','experiment','schematic_goal','value','thm','term','find_theorems'):
                command = None


def layers(edges):
    """Collapse SCCs before computing dependency height."""
    stack, active, index, low, components = [], set(), {}, {}, []

    def visit(k):
        index[k] = low[k] = len(index)
        stack.append(k)
        active.add(k)
        for v in sorted(edges[k]):
            if v not in index:
                visit(v)
                low[k] = min(low[k], low[v])
            elif v in active:
                low[k] = min(low[k], index[v])
        if low[k] == index[k]:
            group = []
            while True:
                v = stack.pop()
                group.append(v)
                active.remove(v)
                if v == k:
                    break
            components.append(sorted(group))

    for k in sorted(edges):
        if k not in index:
            visit(k)
    comp = {k:i for i,g in enumerate(components) for k in g}
    outside = {k:sorted(v for v in vs if comp[k]!=comp[v]) for k,vs in edges.items()}

    @lru_cache(None)
    def height(i):
        return 1 + max((height(comp[v]) for k in components[i] for v in outside[k]),default=-1)

    return outside, {k:height(comp[k]) for k in edges}, [g for g in components if len(g)>1]


def build(root, contracts, arch='ARM', *, focus=True, strict=True, disambiguate=True):
    if strict and not focus:
        raise ValueError('Provider filtering requires name alignment')
    if arch not in (*ARCHES,'all'):
        raise ValueError(arch)
    root = Path(root).resolve()
    files, defs, sources = {}, defaultdict(set), defaultdict(set)
    for scope in ('abstract','design'):
        for sub in ('', *(ARCHES if arch=='all' else [arch])):
            directory = root/scope/sub
            if not directory.is_dir():
                raise ValueError(f'Missing specification directory {directory}')
            for file in sorted(directory.glob('*.thy')):
                if file.resolve()!=file:
                    raise ValueError(f'Linked source {file}')
                path = str(file.relative_to(root))
                data = file.read_bytes()
                files[path] = sha256(data).hexdigest()
                for name,refs in equations(data.decode()):
                    defs[name].update(refs)
                    sources[name].add(path)
    collisions = sorted(k for k,v in sources.items() if len(v)>1)
    if disambiguate:
        for name in collisions:
            del defs[name]
    core, anchors = {}, set()
    for c in contracts:
        stem = re.split(r'_(?:corres|inv|wp|sp|valid|dcorres|ccorres|lift|aux)',c['name'])[0]
        body = re.split(r'\bcorres\b',c['statement'],maxsplit=1)
        names = set(IDENT.findall(body[1])) if len(body)>1 else set()
        symbols = (({stem} | names) & defs.keys()) - STOP
        if focus:
            # Predicates in guards do not identify the operation being refined.
            # Keep both snake_case and camelCase names of the same operation.
            def normalized(name):
                return name.lower().replace('_', '').rstrip("'")
            aligned = {f for f in symbols if normalized(stem).startswith(normalized(f))
                       and len(normalized(f)) >= 4}
            if aligned:
                anchors.add(c['id'])
                longest = max(len(normalized(f)) for f in aligned)
                symbols = {f for f in aligned if len(normalized(f)) == longest}
        core[c['id']] = symbols
    freq = Counter(f for fs in core.values() for f in fs)
    funcs = {k:sorted(f for f in fs if len(f)>=4 and freq[f]<=12) for k,fs in core.items()}
    owners = defaultdict(set)
    for k,fs in funcs.items():
        for f in fs:
            owners[f].add(k)
    edges = {k:sorted({v for f in fs for g in defs[f] if g not in fs for v in owners.get(g,()) if v!=k and (not strict or v in anchors)})
             for k,fs in funcs.items()}
    outside, layer, cycles = layers(edges)
    return dict(arch=arch, sources=files, definitions=len(defs), collisions=collisions,
                symbols=funcs, edges=edges, external=outside, layers=layer, cycles=cycles,
                unknown=sorted(k for k in funcs if not funcs[k]))
