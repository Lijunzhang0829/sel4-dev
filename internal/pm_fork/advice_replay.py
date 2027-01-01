"""Compare recorded advice with new rankings on the same observed decision states."""
from collections import Counter
from pathlib import Path
import argparse
import json
import time

from .history import _apply, _events, _fingerprint, _read, _stamp, NS
from .planning_handoff import progressive, progress
from .planning_outcome import action_ids
from regen.v5.work.theory_graph import dependencies


def replay(source, fresh):
    state = source/'work/state'
    home = fresh/'work/state/refine'
    plan = _read(fresh/'task/replan.json')
    cp = _read(source/'log/resume.json')
    for key, field in [('internal_snapshot','snapshot'),('benchmark_sha256','benchmark'),
                       ('board_sha256','board'),('selected_sha256','selection')]:
        if cp[key] != plan['receipt'][field]:
            raise ValueError('Different checkpoint '+key)
    if (fresh/'log/status.json').exists():
        raise ValueError('Expected unstarted fork')
    contracts = _read(fresh/'task/benchmark.json')['contracts']
    board = _read(home/'board.json')
    selected = _read(home/'selected.json')
    jobs, attempted = {}, set()
    for path in (home/'jobs').glob('*.json'):
        job = _read(path)
        attempted.update(job['inputs'])
        if job['state'] in ('running','queued'):
            jobs[path.stem] = list(job['inputs'])
    start = _stamp(_read(source/'log/status.json')['started_at'])
    end = start + NS*(cp['budget_seconds']-cp['consumed_seconds'])
    stream = []
    signals, checks = {}, {}
    for e in _events(state/'timeline.jsonl'):
        t, kind = e['utc_ns'], e['event_type']
        if t < start:
            progress([e], signals)
        elif t <= end and kind in ('native_finished','selection_committed','job_submitted','job_finished',
                                    'probe_started','probe_finished'):
            stream.append((t,kind,e))
    history = _read(state/'refine/board.json')['events']
    if history[:len(board['events'])] != board['events']:
        raise ValueError('Board prefix mismatch')
    for e in history[len(board['events']):]:
        kind = e['action']
        if kind in ('assign','transfer','plan'):
            raise ValueError('Ownership change needs separate replay')
        if kind in ('need','unneed'):
            stream.append((round(e['time']*NS),kind,e))
    for e in _events(state/'refine/planning.jsonl'):
        if start <= e['utc_ns'] <= end:
            stream.append((e['utc_ns'],'advice',e))
    stats = {name:Counter() for name in ('recorded','replayed')}
    counts = {name:Counter() for name in stats}
    latest, waiting, durations = {}, {}, []
    digest = _fingerprint(selected)
    for t,kind,e in sorted(stream,key=lambda x:x[0]):
        if kind == 'native_finished' and e['status'] in ('passed','partial'):
            ids = e['target_ids'] if e['status']=='passed' else e['verified']
            checks[e['native_run_id']] = t,set(ids)
        elif kind == 'selection_committed':
            _apply(state,e,selected,digest,checks)
            digest = e['after']
            changed = set(e['versions']) | set(e['removed'])
            for k in list(signals):
                if k in changed or changed.intersection(board['needs'].get(k,())):
                    signals.pop(k)
        elif kind == 'job_submitted':
            jobs[e['job_id']] = e['target_ids']
            attempted.update(e['target_ids'])
        elif kind == 'job_finished':
            jobs.pop(e['job_id'],None)
        elif kind == 'probe_finished':
            progress([e],signals)
        elif kind in ('need','unneed'):
            for k in e['ids']:
                needs = board['needs'].setdefault(k,{})
                before = set(needs)
                if kind == 'need':
                    needs[e['provider']] = True
                else:
                    needs.pop(e['provider'],None)
                if (set(needs)^before)-selected.keys():
                    signals.pop(k,None)
        elif kind == 'advice':
            w = e['worker']
            if e['selected'] != len(selected) or e['jobs'] != len(jobs):
                raise ValueError('Decision state mismatch at '+str(t))
            busy = set().union(*jobs.values())
            tick = time.perf_counter()
            now = progressive(plan['groups'],board,set(selected),busy,w,contracts=contracts,
                              attempted=attempted,signals=signals,imports=dependencies(selected,{}))
            durations.append(time.perf_counter()-tick)
            for name,r in [('recorded',e),('replayed',now)]:
                s = stats[name]
                s['calls'] += 1
                c,x = ([v['id'] for v in r[k]] for k in ('complete','explore'))
                counts[name].update(c)
                s['complete'] += len(c)
                s['explore'] += len(x)
                s['blocked_explore'] += sum(bool(v['missing']) for v in r['explore'])
                s['repeated_blocked'] += sum(bool(v['missing'] and signals.get(v['id'],{}).get('probes'))
                                              for v in r['explore'])
                s['warm_complete'] += sum(bool(v['siblings']) for v in r['complete'])
                s['same_top'] += bool(c and latest.get((name,w))==c[0])
                latest[name,w] = c[0] if c else None
                waiting[name,w] = c,x
        if kind in ('probe_started','job_submitted') and (ids:=set(action_ids(e))):
            for name,s in stats.items():
                key = name,e['agent_id']
                if key in waiting:
                    c,x = waiting.pop(key)
                    s['actions'] += 1
                    s['top_hit'] += bool(ids.intersection(c[:1]))
                    s['first_five_hit'] += bool(ids.intersection((c+x)[:5]))
                    s['any_hit'] += bool(ids.intersection(c+x))
    for name,s in stats.items():
        s['unique_complete'] = len(counts[name])
    return dict(stats=stats,selected=len(selected),ranking_ms=round(1000*sum(durations)/len(durations),3),
                scope='Observed actions only. No counterfactual throughput or checker timing.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path)
    parser.add_argument('fresh',type=Path)
    print(json.dumps(replay(**vars(parser.parse_args())),indent=2))
