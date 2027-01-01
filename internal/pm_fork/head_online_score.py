"""Deadline-bounded Refine progress, recommendation follow-through and diagnostics."""
from collections import Counter
import json
from pathlib import Path
import sys

from .history import _apply, _events, _fingerprint, _stamp, NS


def read(path):
    return json.loads(path.read_bytes())


def score(root):
    log, state = root/'log', root/'work/state'
    conf = read(log/'start.json')
    start, stop = (_stamp(conf[k]) for k in ('started_at','deadline_at'))
    selected, checks, pending, first, outcomes = {}, {}, {}, {}, {}
    digest = _fingerprint({})
    counts, probes, follow = Counter(),Counter(),Counter()
    exposed, explored, submitted, attempted = set(),set(),set(),set()
    times = []
    impressions = Counter()
    shown = {}
    actions = {}
    submits = {}
    timeline = log/'timeline.jsonl'
    if not timeline.exists():
        timeline = state/'timeline.jsonl'
    for e in _events(timeline):
        t = e['utc_ns']
        if t<start or t>stop or e.get('scope','refine')!='refine':
            continue
        if e['campaign_id'] != conf['run_id']:
            raise ValueError('Foreign event')
        op,agent = e['event_type'],e.get('agent_id')
        counts[op] += 1
        if op=='native_finished' and e['operation'] in ('check','check-batch') and e['status'] in ('passed','partial'):
            ids = e['target_ids'] if e['status']=='passed' else e['verified']
            checks[e['native_run_id']] = t,set(ids)
        elif op=='selection_committed':
            if e['selection_seq']!=len(times)+1:
                raise ValueError('Discontinuous transaction')
            _apply(state,e,selected,digest,checks)
            digest = e['after']
            times.append(((t-start)/NS,len(selected)))
        elif op=='planning_recommendation':
            for owner,complete,explore in e['recommendations']:
                if owner!=agent:
                    continue
                pending[agent] = (complete,explore)
                shown.setdefault((agent,'complete',complete),t)
                impressions[(agent,'complete',complete)] += 1
                if explore:
                    shown.setdefault((agent,'explore',explore),t)
                    impressions[(agent,'explore',explore)] += 1
                exposed.add(complete)
                if explore:
                    explored.add(explore)
        elif op=='probe_finished':
            probes[e['status']] += 1
        elif op in ('probe_queued','job_submitted'):
            ids = set(e['target_ids']) if op=='job_submitted' else {e.get('logical_target')}-{None}
            if not ids:
                continue
            attempted.update(ids)
            for k in ids:
                actions[agent,k] = t
                if op=='job_submitted':
                    submits[agent,k] = t
            if op=='job_submitted':
                submitted.update(ids)
            if agent in pending:
                complete,explore = pending.pop(agent)
                match = 'complete' if complete in ids else 'explore' if explore in ids else 'other'
                follow[match] += 1
                first.setdefault(agent,match)
    outcomes['role_target'] = {}
    for label in ('complete','explore'):
        views = [(a,k,t) for (a,kind,k),t in shown.items() if kind==label]
        submitted_after = [(a,k) for a,k,t in views if submits.get((a,k),0)>t]
        outcomes['role_target'][label] = dict(
            displays=sum(impressions[a,label,k] for a,k,t in views),
            distinct=len(views),acted=sum(actions.get((a,k),0)>t for a,k,t in views),
            submitted=len(submitted_after),in_cutoff_after_submission=sum(k in selected for a,k in submitted_after))
    cutoff = log/'cutoff/selected.json'
    if cutoff.exists():
        outcomes['matches_cutoff'] = read(cutoff)==selected
    usage = log/'campaign-usage.json'
    if usage.exists():
        outcomes['tokens'] = read(usage)['before_deadline']
    samples = [s for s in _events(root/'samples.jsonl') if start<=s['time']*NS<=stop] if (root/'samples.jsonl').exists() else []
    if len(samples)>1:
        def cpu(row):
            return int(row['cpu'].split()[1])/1e6
        outcomes['resources'] = dict(samples=len(samples),
            mean_cpu_cores=round((cpu(samples[-1])-cpu(samples[0]))/(samples[-1]['time']-samples[0]['time']),2),
            peak_GiB=round(max(s['memory'] for s in samples)/2**30,2),
            min_available_GiB=round(min(s['available'] for s in samples)/2**30,2),
            events=samples[-1]['events'])
    hard = set(read(Path('docs/pm-v5/reuse-audit/historical_groups.json'))['groups']['both'])
    return dict(run=root.name,accepted=len(selected),selection_digest=digest,
        five_minute_counts=[next((n for t,n in reversed(times) if t<=i),0)
                            for i in range(300,conf['budget_seconds']+1,300) if cutoff.exists() or (times and i<=times[-1][0])],
        first_seconds=round(times[0][0],1) if times else None,distinct_attempted=len(attempted),
        distinct_submitted=len(submitted),probes=probes,first_match=first,next_action=follow,
        hard_attempted=sorted(hard&attempted),hard_accepted=sorted(hard&selected.keys()),
        distinct_complete_shown=len(exposed),distinct_explore_shown=len(explored),
        events={k:counts[k] for k in ('planning_recommendation','job_submitted','job_finished',
            'selection_committed','queue_worker_ready','queue_worker_exit','probe_queued')},**outcomes)


if __name__ == '__main__':
    for arg in sys.argv[1:]:
        print(json.dumps(score(Path(arg)),indent=2))
