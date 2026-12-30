"""Read-only bench driver for the live task order at one real checkpoint."""
import json
from pathlib import Path
import sys
import subprocess


def inspect():
    sys.path.insert(0, '/work')
    from board import Board
    from native import Inventory
    # Normal initialization takes a write lock. Do not recover or advance state here.
    inv = Inventory.__new__(Inventory)
    inv.scope = 'refine'
    inv.home = Path('/work/state/refine')
    inv.index = inv.home / 'selected.json'
    inv.spec = json.loads(Path('/task/benchmark.json').read_bytes())
    inv.by_id = {r['id']:r for r in inv.spec['contracts']}
    board = Board.__new__(Board)
    board.inv = inv
    board.file = inv.home / 'board.json'
    board.jobs = inv.home / 'jobs'
    data, selected = board.read(), inv.selected()
    busy = set()
    for path in board.jobs.glob('*.json'):
        job = json.loads(path.read_bytes())
        if job['state'] in ('queued', 'running'):
            busy.update(job['inputs'])
    workers = {}
    covered = set()
    for worker in data['active_workers']:
        rows = board.tasks(worker, snapshot=(data, selected))
        ids = {t['id'] for t in rows}
        if covered & ids or ids & selected.keys():
            raise ValueError('Duplicate or completed assignment')
        covered.update(ids)
        candidates = [t for t in rows if t['id'] not in busy]
        ready = [t for t in candidates if not t['waiting']]
        workers[worker] = dict(open=len(rows), eligible=len(candidates), ready=len(ready),
                               first=[t['id'] for t in candidates[:4]],
                               ready_first=[t['id'] for t in ready[:4]])
        if Path('/task/replan.json').is_file():
            advice = json.loads(subprocess.check_output(
                [sys.executable, '-IB', '/task/replan.py', worker]))
            if any(r['id'] not in ids - busy for rows in advice.values() for r in rows):
                raise ValueError('Unsafe recommendation')
            workers[worker]['advice'] = advice
    pool = inv.by_id.keys() - selected.keys() - covered
    return dict(selected=len(selected), pending_targets=len(busy), unassigned=sorted(pool),
                workers=workers)


if __name__ == '__main__':
    print(json.dumps(inspect()))
