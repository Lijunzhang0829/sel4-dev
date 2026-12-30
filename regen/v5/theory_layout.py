"""Check candidate Theory boundaries against known imports, without rewriting proofs."""
from collections import Counter
from graphlib import CycleError, TopologicalSorter
from itertools import combinations


def _check_partition(groups, graph):
    flat = [i for group in groups for i in group]
    if (any(not group for group in groups) or len(flat) != len(set(flat))
            or set(flat) != set(graph) or any(not set(d) <= graph.keys() for d in graph.values())):
        raise ValueError("Invalid partition or unknown provider")


def _closure(graph):
    closure = {}
    for node in TopologicalSorter(graph).static_order():
        deps = graph[node]
        closure[node] = set(deps).union(*(closure[i] for i in deps))
    return closure


def _project(groups, graph, original):
    # Group keys are stable member IDs. Dependencies inside the group become local order.
    owner = {i: key for key, group in groups.items() for i in group}
    external = {key: {owner[d] for i in group for d in graph[i]} - {key}
                for key, group in groups.items()}
    depth, visible, extra = {}, {}, {}
    for key in TopologicalSorter(external).static_order():
        deps = external[key]
        depth[key] = len(groups[key]) + max((depth[d] for d in deps), default=0)
        prefix = set().union(*(visible[d] for d in deps))
        for i in groups[key]:
            extra[i] = len(prefix - original[i])
            prefix.add(i)
        visible[key] = prefix
    return dict(imports={k: sorted(v) for k, v in external.items()},
                max_extra=max(extra.values(), default=0), total_extra=sum(extra.values()),
                serial_path=max(depth.values(), default=0))


def refine(groups, graph, max_extra=0):
    """Greedily split a proposed partition until dependencies and visibility are safe.

    Library nodes must be supplied as singleton groups. Each trial includes all
    downstream consumers. A changed context still needs independent native checking.
    """
    if max_extra is not None and (type(max_extra) is not int or max_extra < 0):
        raise ValueError("Expected a nonnegative context budget")
    _check_partition(groups, graph)
    graph = {i: sorted(graph[i]) for i in sorted(graph)}
    original = _closure(graph)
    order = {i: n for n, i in enumerate(original)}
    raw = {min(g): sorted(g, key=order.get) for g in groups}
    try:
        proposed = _project(raw, graph, original)
        del proposed["imports"]
    except CycleError:
        proposed = None

    parts = {i: [i] for i in graph}
    owner = {i: i for i in graph}
    rejected = Counter()
    result = _project(parts, graph, original)
    # Prefer direct imports within a proposed group over unrelated pairs.
    candidates = [pair for g in raw.values() for pair in combinations(sorted(g), 2)]
    for i, j in sorted(candidates, key=lambda p: (
            not (p[0] in graph[p[1]] or p[1] in graph[p[0]]), p)):
        a, b = sorted((owner[i], owner[j]))
        if a == b:
            continue
        trial = parts.copy()
        trial[a] = sorted(parts[a]+trial.pop(b), key=order.get)
        try:
            projection = _project(trial, graph, original)
        except CycleError:
            rejected["cycle"] += 1
            continue
        if max_extra is not None and projection["max_extra"] > max_extra:
            rejected["context"] += 1
            continue
        parts = trial
        result = projection
        for k in parts[a]:
            owner[k] = a
    return dict(groups=parts, proposed=proposed, rejected_pair_attempts=dict(rejected), **result)
