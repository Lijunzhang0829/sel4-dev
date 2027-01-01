"""Replay committed imports and demand changes; evaluate hypothetical seal barriers."""
import json
import sys
from collections import Counter
from pathlib import Path
from time import perf_counter
from statistics import median

from regen.v5.work.theory_graph import cycle, dependencies, isolate
from .planning_handoff import expand
from .planning_screen import read, plan, replay, _Clock, _fingerprint


def screen(root):
    log = root/'log'
    bench = read(root/'task/benchmark.json')
    clock = _Clock(read(log/'status.json'),read(log/'resume.json') if (log/'resume.json').exists() else {})
    seeds = {}
    for threshold in (.25,.65):
        seeds[threshold] = {k:g['name'] for g in plan(bench,min_similarity=threshold)['theories']
                            if len(g['contract_ids'])>1 for k in g['contract_ids']}
    stats = Counter()
    seen = set()
    ms = []
    def observe(chosen, needs, op):
        stats[op] += 1
        edges = dependencies(chosen,needs)
        for threshold, groups in seeds.items():
            stats[f'cyclic_{threshold}'] += bool(cycle(groups,edges))
        start = perf_counter()
        audit = []
        placement = expand(seeds[.65],bench['contracts'],needs,set(chosen),
                           imports=dependencies(chosen,{}),audit=audit)
        ms.append(1000*(perf_counter()-start))
        usable,blocked,_ = isolate(edges)
        if blocked:
            stats['raw_cycle'] += 1
            if blocked.intersection(placement) or not audit:
                raise ValueError('Unreported cyclic demands')
        if cycle(placement,usable):
            raise ValueError('Cyclic recommendation')
        stats['splits'] += any('split' in r for r in audit)
        stats['rejections'] += sum('rejected' in r for r in audit)
        seen.update(placement.keys()-seeds[.65].keys())
        # A verified edge would have been hidden by waiting for every sibling.
        if op=='selection_committed':
            open_groups = {g for k,g in placement.items() if k not in chosen}
            for k in chosen.keys()-published:
                for p in chosen[k]['imports']:
                    if placement.get(p) in open_groups and placement.get(k)!=placement.get(p):
                        stats['early_imports'] += 1
            published.clear()
            published.update(chosen)

    published = set()
    _,_,windows = replay(root,6,[clock.duration],on_change=observe)
    final = read(log/'cutoff/selected.json')
    if windows[0][1]!={k:_fingerprint(v) for k,v in final.items()}:
        raise ValueError('Cutoff mismatch')
    return dict(run=root.name,verified=len(final),events=len(ms),dynamic_ids=len(seen),
                median_ms=round(median(ms),3),p95_ms=round(sorted(ms)[int(.95*len(ms))],3),**stats)


if __name__=='__main__':
    for arg in sys.argv[1:]:
        print(json.dumps(screen(Path(arg))),flush=True)
