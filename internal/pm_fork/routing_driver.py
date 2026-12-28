"""Offline example. Run in each engine, on real queued proofs and explicit busy/idle scenarios."""
from collections import Counter
from graphlib import TopologicalSorter
import inspect
import json
from pathlib import Path
import sys


def run(home, summary, routing):
    selected = json.loads((home/'selected.json').read_bytes())
    supports_busy = 'busy' in inspect.signature(routing.prediction).parameters
    result = Counter()
    for path in sorted((home/'jobs').glob('*.json')):
        job = json.loads(path.read_bytes())
        if job['state'] not in ('queued','running'):
            continue
        result['pending'] += 1
        roots = job['inputs']
        entries = {**selected, **roots}
        graph = {}
        todo = list(roots)
        while todo:
            k = todo.pop()
            if k in graph or k not in entries:
                continue
            graph[k] = entries[k]['imports']
            todo.extend(graph[k])
        order = list(TopologicalSorter(graph).static_order())
        if set(order)-graph.keys():
            result['blocked'] += 1
            continue
        requested = routing.versions(order,entries)
        for lane in summary['residents'].values():
            # Two deterministic test inputs, not measurements of actual queue time.
            for busy, forecast, label in [(True, -30, 'busy_overdue'),(False, 30, 'idle_early')]:
                state = dict(versions=lane['versions'],until=100+forecast)
                kw = {'busy':busy} if supports_busy else {}
                estimate = routing.prediction(state,requested,roots,100,**kw)
                result[label+'_wait_sum_s'] += estimate['wait_s']
                result[label+'_predictions'] += 1
                result[label+'_dependency_misses'] += len(estimate['misses'])
    return dict(scenario='hypothetical forecast ±30 seconds on pending jobs', **result)


if __name__=='__main__':
    sys.path.insert(0,'/work')
    import routing
    print(json.dumps(run(Path('/work/state/refine'),json.loads(Path('/semantic.json').read_bytes()),routing)))
