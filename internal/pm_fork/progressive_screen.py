"""L0/L1. Freeze rankings before opening outcome labels."""
from itertools import combinations
from pathlib import Path
import sys
from collections import Counter
from .planning_screen import replay, read, _fingerprint, plan


def evaluate(root):
    bench = read(root/'task/benchmark.json')
    seeds = {}
    for t in (.15,.25,.35,.45,.55,.65):
        seeds[t] = [g['contract_ids'] for g in plan(bench,min_similarity=t)['theories']
                    if len(g['contract_ids'])>1]
    def rank(data,selected,busy,needs,attempted,_jobs,imports):
        from .planning_handoff import progressive
        proposals = {}
        for t in (.25,.45,.65):
            groups = {k:str(i) for i,g in enumerate(seeds[t]) for k in g}
            ids = [r['id'] for r in data['contracts']]
            board = dict(owners=dict.fromkeys(ids,'all'),active_workers=['all'],needs=needs)
            for name, rows in progressive(groups,board,selected,busy,'all',6,
                                          attempted=attempted,imports=imports,contracts=data['contracts']).items():
                proposals[name+str(t)] = [r['id'] for r in rows]
        return proposals
    groups,_,windows = replay(root,6,range(1800,14401,1800),rank)
    final = read(root/'log/cutoff/selected.json')
    if final.keys()!=groups.keys():
        raise ValueError('Incomplete archive')
    deps = {k:set(v['imports']) for k,v in final.items()}
    hard = set(read(Path('docs/pm-v5/reuse-audit/historical_groups.json'))['groups']['both'])
    print(root.name,flush=True)
    for t,gs in seeds.items():
        pairs = [pair for g in gs for pair in combinations(g,2)]
        related = sum(bool(i in deps[j] or j in deps[i] or deps[i]&deps[j]) for i,j in pairs)
        print(t,len(gs),sum(map(len,gs)),related,len(pairs))
    for mode in windows[0][2]:
        hits, multi, ids = 0,0,[]
        for _,versions,orders in windows:
            valid = {k for k,v in versions.items() if _fingerprint(final[k])==v}
            counts = Counter(p for k in final.keys()-versions.keys() for p in deps[k])
            for k in orders[mode]:
                hits += deps[k]<=valid
                multi += counts[k]>=2
                ids.append(k)
        print(mode,len(ids),hits,multi,len(set(ids)),len(hard.intersection(ids)),flush=True)


if __name__=='__main__':
    for root in sys.argv[1:]:
        evaluate(Path(root))
