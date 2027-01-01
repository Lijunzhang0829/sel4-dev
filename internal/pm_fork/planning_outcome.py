"""Compare recorded outcomes of two finished planning forks, without proof text."""
from collections import Counter
import json
from pathlib import Path
import sys

from .history import _Clock, _events, _window, NS, _read, _fingerprint
from .store import require


def action_ids(event):
    if event['event_type']=='probe_started' and 'logical_target' in event:
        # --id may be just a carrier context for a raw probe.
        target = event['logical_target']
        return [target] if target else []
    return event['target_ids']


def follow(rows, attempts, accepted):
    """First observed action per goal after a same-role suggestion. Not causal."""
    by_role = {}
    result = {}
    pressure = 0
    for row in sorted(rows,key=lambda r:r['utc_ns']):
        pressure += row['pressure']
        worker = row['worker']
        by_role[worker] = by_role.get(worker,0)+1
        for mode in ('complete','explore'):
            for item in row[mode]:
                result.setdefault((worker,item['id'],mode),row['utc_ns'])
    report = dict(calls=by_role,pressure=pressure)
    for mode in ('complete','explore'):
        keys = {(w,k):t for (w,k,m),t in result.items() if m==mode}
        later = {k for t,w,k in attempts if (w,k) in keys and keys[w,k]<t}
        report[mode] = dict(unique=len({k for w,k in keys}),later=len(later),
                            later_accepted=sorted(later & accepted))
    first = {}
    for t,w,k in sorted(attempts):
        first.setdefault(k,(w,t))
    before_first = {k for (w,k,m),t in result.items()
                    if k in first and w==first[k][0] and t<first[k][1]}
    report['before_first_accepted'] = sorted(before_first&accepted)
    return report


def refresh_stats(rows, seeds):
    """Simulate sending only changed lists, comparing the whole advice payload."""
    last = {}
    shifts = set()
    repeats = 0
    total = saved = 0
    for r in sorted(rows,key=lambda r:r['utc_ns']):
        packet = {key:r[key] for key in ('complete','explore')}
        size = len(json.dumps(packet).encode())
        total += size
        if last.get(r['worker'])==(packet,r['pressure']):
            repeats += 1
            saved += max(0,size-len('unchanged'))
        last[r['worker']] = packet,r['pressure']
        for item in r['complete']+r['explore']:
            if item['group']!=seeds.get(item['id']):
                shifts.add(item['id'])
    return dict(repeats=repeats,bytes=total,avoidable_bytes=saved,regrouped=sorted(shifts))


def outcome(root, start, end, groups):
    status = _read(root/'log/status.json')
    clock = _Clock(status,_read(root/'log/resume.json'))
    before = _window(root,start,start,False)
    after = _window(root,start,end,False)
    initial = set(before['selected_ids'])
    delta = set(after['selected_ids'])-initial
    require(before['selection_sha256']==after['initial_sha256'],'Start mismatch')
    pending = {}
    attempts = []
    batches = []
    checks = Counter()
    passed_jobs = {}
    routes = Counter()
    # Only count work following prewarm in the current arm.
    model_start = status['consumed_seconds']
    timeline = root/'work/state/timeline.jsonl'
    if not timeline.is_file():
        timeline = root/'log/timeline.jsonl'
    for e in _events(timeline):
        at = clock.elapsed(e['utc_ns'])
        if at is None or at>end*NS or e.get('scope','refine')!='refine':
            continue
        op = e['event_type']
        if at<=start*NS:
            if op=='job_submitted':
                pending[e['job_id']] = e['target_ids']
            elif op=='job_finished':
                pending.pop(e['job_id'],None)
        elif at>model_start*NS:
            if op=='checker_route':
                routes[e['route']]+=1
            if op=='native_finished' and e.get('status')=='passed' and e.get('job_id') and e['operation'] in ('check','check-batch'):
                passed_jobs[e['job_id']]=e['seconds']
            if op=='selection_committed':
                batches.append(set(e['versions']))
            if op in ('probe_started','job_submitted'):
                checks[op]+=1
                ids = action_ids(e)
                if not ids:
                    checks['unattributed']+=1
                for k in ids:
                    attempts.append((e['utc_ns'],e['agent_id'],k))
            elif op=='probe_finished':
                checks['probe_finished_'+e['status']]+=1
            elif op=='job_deferred':
                checks['deferred_'+e['reason']]+=1
            elif op=='probe_acquired':
                checks['probe_wait']+=e['wait_seconds']
    backlog = set().union(*pending.values())
    new = delta-backlog
    tried = {k for t,w,k in attempts}-initial-backlog
    unique = set()
    sizes = []
    for batch in batches:
        added = batch & new - unique
        if added:
            sizes.append(len(added))
            unique.update(added)
    log = root/'work/state/refine/planning.jsonl'
    calls = [r for r in _events(log) if model_start*NS<(clock.elapsed(r['utc_ns']) or 0)<=end*NS] if log.exists() else []
    advice = follow(calls,attempts,new)
    if calls:
        advice.update(refresh_stats(calls,_read(root/'task/replan.json')['groups']))
    return dict(routes=routes,passed_jobs=passed_jobs,start_hash=after['initial_sha256'],start_count=len(initial),
                recovery=model_start-start,net=after['net'],added=sorted(delta),
                removed=sorted(initial-set(after['selected_ids'])),pending_jobs=len(pending),
                pending_ids=sorted(backlog),pending_added=len(backlog&delta),outside=sorted(new),
                batch_sizes=sizes,tried=len(tried),activity=checks,usage=after['recorded_usage'],
                advice=advice,
                labels={name:dict(eligible=len(ids-initial-backlog),tried=sorted(ids&tried),
                                  passed=sorted(ids&new)) for name,ids in groups.items()})


def audit(root, start, end):
    log = root/'log'
    result = _read(log/'result.json')
    require(result['remaining_seconds']==0 and result['budget_seconds']==end,
            'Arm did not finish the paired budget')
    initial, final = [_read(log/('environment-'+key+'.json'))['files'] for key in ('manifest','end')]
    changed = sorted(k for k in initial.keys()|final.keys() if initial.get(k)!=final.get(k))
    verified = _window(root,start,end,False)
    cutoff = _read(log/'cutoff/selected.json')
    require(_fingerprint(cutoff)==verified['selection_sha256'],'Cutoff does not match verified transactions')
    return dict(integrity=result['log_integrity'],changed_files=changed,
                usage_issues=result['usage'].get('issues',[]),cutoff_verified=True)


def report(pair):
    meta = _read(pair/'pair.json')
    require(meta.get('planning_changes'),'Expected a planning pair')
    roots = [pair/item['branch'] for item in meta['branches']]
    labels = _read(Path(__file__).resolve().parents[2]/'docs/pm-v5/reuse-audit/historical_groups.json')
    groups = {k:set(labels['groups'][k]) for k in ('both','high_probe','deadline_tail')}
    start = meta['branches'][0]['active_seconds']
    end = start + meta['branches'][0]['remaining_seconds']
    for p in roots:
        resume = _read(p/'log/resume.json')
        require(resume['internal_snapshot']==meta['snapshot'] and
                resume['benchmark_sha256']==labels['benchmark_sha256'] and
                resume['budget_seconds']==end,'Different checkpoint, labels or budget')
    a,b = [outcome(p,start,end,groups) for p in roots]
    require(a['start_hash']==b['start_hash'] and a['pending_ids']==b['pending_ids'],'Unequal starts')
    for root, arm in zip(roots,(a,b)):
        arm['audit'] = audit(root,start,end)
    jobs = [arm.pop('passed_jobs') for arm in (a,b)]
    common = jobs[0].keys() & jobs[1].keys()
    native = [round(sum(d[k] for k in sorted(common)),3) for d in jobs]
    return dict(common_jobs=len(common),common_native_seconds=native,seconds=end-start,baseline=a,candidate=b,common=sorted(set(a['outside'])&set(b['outside'])))


if __name__=='__main__':
    print(json.dumps(report(Path(sys.argv[1])),indent=2))
