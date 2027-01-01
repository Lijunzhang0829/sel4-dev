"""Check logical Theory contraction without gating native proof publication."""
from collections import Counter
from graphlib import CycleError, TopologicalSorter
import hashlib
import json


def dependencies(selected, needs):
    # A committed version supersedes a consumer's speculative requests.
    edges = {k: tuple(sorted(v)) for k, v in needs.items() if k not in selected and v}
    for key, item in selected.items():
        providers = list(item.get('imports', ()))
        for lib in item.get('libraries', ()):
            raw = json.dumps(lib, sort_keys=True, ensure_ascii=False).encode()
            name = 'Library_' + hashlib.sha256(raw).hexdigest()
            edges[name] = tuple(lib['imports'])
            providers.append(name)
        if providers:
            edges[key] = tuple(providers)
    return edges


def cycle(groups, edges):
    # A singleton spec must not be confused with a group of the same name.
    def vertex(k):
        return ('group', groups[k]) if k in groups else ('spec', k)

    graph = TopologicalSorter()
    for consumer, providers in sorted(edges.items()):
        src = vertex(consumer)
        for provider in providers:
            dst = vertex(provider)
            if src != dst or consumer == provider:
                graph.add(src, dst)
    try:
        graph.prepare()
    except CycleError as exc:
        return [name for _, name in reversed(exc.args[1])]
    return []


def isolate(edges):
    """Exclude unresolved cyclic requests from placement only, never from the board."""
    conflicts = []
    blocked = set()
    while path := cycle({}, edges):
        conflicts.append(dict(spec_cycle=path))
        blocked.update(path)
        edges = {k:tuple(p for p in ps if p not in blocked)
                 for k,ps in edges.items() if k not in blocked}
    return edges, blocked, conflicts


def validate(groups, edges):
    path = cycle({}, edges) or cycle(groups, edges)
    if path:
        raise ValueError('Theory dependency cycle: ' + ' -> '.join(path))


def reconcile(groups, edges, *, total=False):
    """Return a safe grouping and an audit of quarantined specs and split groups."""
    result = groups.copy()
    usable, blocked, conflicts = isolate(edges)
    occupied = set(groups.values())

    def separate(k):
        if total:
            name = 'Solo_'+k
            while name in occupied and name != result[k]:
                name += '_'
            occupied.add(name)
            result[k] = name
        else:
            del result[k]

    for k in sorted(blocked.intersection(result)):
        separate(k)
    while path := cycle(result, usable):
        sizes = Counter(result.values())
        split = {g for g in path if sizes[g] > 1}
        if not split:
            raise ValueError('Unresolvable contraction cycle')
        conflicts.append(dict(group_cycle=path, split=sorted(split)))
        for k in sorted(result):
            if result[k] in split:
                separate(k)
    return result, usable, blocked, conflicts
