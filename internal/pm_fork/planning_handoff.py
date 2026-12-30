"""Standalone read-only planning advice for a copied ProofMason checkpoint."""
import argparse
from collections import Counter
import fcntl
import json
from pathlib import Path


def load(path):
    return json.loads(path.read_bytes())


def current(home):
    # Match the inventory lock, without running transaction recovery or writing state.
    with (home/'lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        board = load(home/'board.json')
        selected = set(load(home/'selected.json'))
        jobs = [load(p) for p in sorted((home/'jobs').glob('*.json'))]
    pending = [j for j in jobs if j['state'] in ('queued', 'running')]
    busy = {k for j in pending for k in j['inputs']}
    return board, selected, busy, len(pending)


def advise(groups, board, selected, busy, worker, limit=4):
    if worker not in board['active_workers'] or limit < 1:
        raise ValueError('Expected an active worker and positive limit')
    owners = board['owners']
    todo = owners.keys() - selected
    needs = board['needs']
    requests = Counter(p for k in todo for p in needs.get(k, {}))
    result = {'complete': [], 'explore': []}
    for k in sorted(todo - busy):
        if board.get('on_reopen', {}).get(k, owners[k]) != worker:
            continue
        providers = set(needs.get(k, {}))
        missing = sorted(providers - selected)
        row = dict(id=k, group=groups.get(k), requested_by=requests[k],
                   ready=len(providers & selected), missing=missing)
        result['explore' if missing else 'complete'].append(row)
    for rows in result.values():
        rows.sort(key=lambda row: (-row['requested_by'], -row['ready'], row['id']))
        del rows[limit:]
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('worker')
    args = parser.parse_args()
    plan = load(Path(__file__).with_name('replan.json'))
    data, published, pending, _ = current(Path('/work/state/refine'))
    print(json.dumps(advise(plan['groups'], data, published, pending, args.worker)))
