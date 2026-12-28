"""Compare first and subsequent library users with the graph of target imports.

Read-only inputs from reuse-001 and abstraction.csv. Emit a row for each use in
a later acceptance batch. The first batch may have multiple targets. A name
match is explicit text, not kernel evidence or causal credit to a provider.
"""
import csv
import json
from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

HERE = Path(__file__).resolve().parent
STAGE = HERE.parents[2] / 'reports/proofmason-refine-reuse-a6-auto-8h-20261226-001'


def analyze():
    selected = json.loads((STAGE/'work/state/refine/selected.json').read_bytes())
    users = defaultdict(set)
    for target, body in selected.items():
        for lib in body.get('libraries', []):
            content = json.dumps(lib, sort_keys=True, ensure_ascii=False).encode()
            users['Library_'+sha256(content).hexdigest()].add(target)
    assert len(users) == 39 and sum(map(len, users.values())) == 103

    seq, accepted, submitted, jobs = {}, {}, {}, {}
    with (STAGE/'log/timeline.jsonl').open() as stream:
        for line in stream:
            event = json.loads(line)
            if event['event_type'] == 'job_submitted':
                jobs[event['job_id']] = event['utc_ns']
            if event['event_type'] == 'selection_committed':
                assert not event['removed'] and not event['replaced']
                for target in event['added']:
                    assert target not in seq
                    seq[target] = event['selection_seq']
                    accepted[target] = event['utc_ns']
                    submitted[target] = jobs[event['job_id']]
    assert set(seq) == set(selected) and len(seq) == 287

    @lru_cache(None)
    def closure(t):
        parents = set(selected[t]['imports'])
        return parents.union(*(closure(parent) for parent in parents))

    def ids(s):
        return '|'.join(sorted(s))

    names = defaultdict(set)
    with (HERE/'abstraction.csv').open() as stream:
        for fact in csv.DictReader(stream):
            if fact['provider_kind'] == 'library':
                key = fact['provider']
                assert key in users
                for target in filter(None, fact['direct_consumer_ids'].split('|')):
                    assert target in users[key]
                    names[key, target].add(fact['name'])

    rows = []
    for key, targets in sorted(users.items()):
        first_seq = min(seq[t] for t in targets)
        first = {t for t in targets if seq[t] == first_seq}
        first_names = set().union(*(names[key, t] for t in first))
        for t in sorted(targets-first, key=lambda target: (seq[target], target)):
            prior = {u for u in targets if seq[u] < seq[t]}
            shared = names[key, t] & first_names
            before = accepted[min(first)] < submitted[t]
            outside = not (closure(t) & first)
            # The strict subset also excludes a path to any later intermediary
            # target that directly lists the same library in an earlier batch.
            outside_all = not (closure(t) & prior)
            rows.append(dict(target=t, library=key, first_targets=ids(first),
                             first_batch=first_seq, consumer_batch=seq[t],
                             prior_targets=ids(prior), published_before_submit=before,
                             no_path_to_first=outside, no_path_to_any_prior=outside_all,
                             no_target_imports=not selected[t]['imports'],
                             names=ids(names[key, t]), shared_with_first=ids(shared),
                             prior_same=bool(before and shared),
                             matched=bool(outside and before and shared),
                             strict=bool(outside_all and before and shared)))
    assert len(rows) == 56
    return rows


if __name__ == '__main__':
    rows = analyze()
    for flag in [None, 'published_before_submit', 'no_path_to_first', 'no_path_to_any_prior',
                 'shared_with_first', 'prior_same', 'matched', 'strict', 'no_target_imports']:
        subset = [r for r in rows if not flag or r[flag]]
        print(flag or 'later', len(subset), len({r['target'] for r in subset}),
              len({r['library'] for r in subset}))
    for flag, condition in [('strict_no_imports', lambda row: row['no_target_imports']),
                            ('strict_unique_first', lambda row: '|' not in row['first_targets'])]:
        subset = [r for r in rows if r['strict'] and condition(r)]
        print(flag, len(subset), len({r['target'] for r in subset}),
              len({r['library'] for r in subset}))
    with (HERE/'library_paths.csv').open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)

