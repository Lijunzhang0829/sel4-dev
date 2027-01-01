"""Compare 30-minute prefixes. Run with PYTHONPATH=regen/v5/work."""
from collections import Counter, defaultdict
import json
from pathlib import Path

from .history import project, _events, _stamp, NS

ROOT = Path('reports')
RUNS = {'baseline':'proofmason-refine-cost-a6-auto-8h-20261229-001',
        'E':'pm-head-e-1231-001','E+':'pm-head-eplus-1231-001'}


def read(path):
    return json.loads(path.read_bytes())


def summarize(views, actions, selected, requested, all_actions):
    rows = []
    sequences = defaultdict(list)
    for (worker,k),times in views.items():
        for t in times:
            sequences[worker].append((t,k))
        acts = actions[worker,k]
        rows.append(dict(worker=worker,goal=k,shows=len(times),
                         first_s=round(times[0],1),last_s=round(times[-1],1),
                         minutes=len({int(t//60) for t in times}),
                         requested=requested[worker,k],actions_after=sum(t>times[0] for t in acts),
                         any_action=bool(all_actions[k]),selected=k in selected))
    total = sum(r['shows'] for r in rows)
    adjacent = 0
    minute_views = {}
    for worker,seq in sequences.items():
        seq.sort()
        adjacent += sum(a==b for (_,a),(_,b) in zip(seq,seq[1:]))
        for t,k in seq:
            minute_views[worker,int(t//60)] = k
    stale = [r for r in rows if not r['actions_after']]
    never = [r for r in rows if not r['any_action']]
    return dict(shows=total,pairs=len(rows),extra_shows=total-len(rows),
                adjacent_repeat=adjacent,adjacent_total=total-len(sequences),
                no_followup_pairs=len(stale),no_followup_shows=sum(r['shows'] for r in stale),
                no_action_pairs=len(never),no_action_shows=sum(r['shows'] for r in never),
                repeated_no_action_pairs=sum(r['shows']>1 for r in never),
                no_action_without_main=sum(r['shows'] for r in never if r['worker']!='main'),
                shows_without_main=sum(r['shows'] for r in rows if r['worker']!='main'),
                minute_sample=len(minute_views),
                minute_no_action=sum(not all_actions[k] for k in minute_views.values()),
                top=sorted(rows,key=lambda r:-r['shows']))


def audit(run, hard):
    root = ROOT/run
    p = project(root,1800)
    conf = read(root/'log/start.json')
    assert p['initial_count']==0 and len(conf['segments'])==1
    start = _stamp(conf['started_at'])
    actions, all_actions = defaultdict(list),defaultdict(list)
    views = {label:defaultdict(list) for label in ('complete','explore')}
    needs, live, submits, probes = defaultdict(set),set(),set(),Counter()
    requested = Counter()
    times = []
    for e in _events(root/'log/timeline.jsonl'):
        t = (e['utc_ns']-start)/NS
        if not 0<=t<=1800 or e.get('scope','refine')!='refine':
            continue
        op,w = e['event_type'],e.get('agent_id')
        if op=='selection_committed':
            live.difference_update(e['removed'])
            live.update(e['added'])
            times.append((t,len(live)))
        elif op in ('board_need','board_unneed'):
            for k in e['ids']:
                (needs[k].add if op=='board_need' else needs[k].discard)(e['provider'])
        elif op=='planning_recommendation':
            for owner,a,b in e['recommendations']:
                if owner==w:
                    views['complete'][w,a].append(t)
                    if b:
                        views['explore'][w,b].append(t)
                    requested[w,a] += any(a in deps and k not in live for k,deps in needs.items())
        elif op in ('job_submitted','probe_queued'):
            ids = e['target_ids'] if op=='job_submitted' else [e.get('logical_target')]
            for k in ids:
                if k:
                    actions[w,k].append(t)
                    all_actions[k].append(t)
                    if op=='job_submitted':
                        submits.add(k)
        elif op=='probe_finished':
            probes[e['status']]+=1
    assert live==set(p['selected_ids'])
    attempted = {k for k in all_actions if all_actions[k]}
    p.update(counts=[next((c for t,c in reversed(times) if t<=s),0) for s in range(300,1801,300)],
             first_s=round(times[0][0],1),attempted=len(attempted),submitted=len(submits),
             hard_attempted=sorted(attempted&hard),hard_pass=sorted(live&hard),probes=probes,
             slots=conf['native_slots'])
    if views['complete']:
        from .head_counterfactual import compare
        decisions = []
        p['swap'] = compare(root,decisions)
        assert len(decisions)==sum(map(len,views['complete'].values()))
        same = Counter((w,k) for w,k,valid,alt in decisions if valid and k==alt)
        different = Counter((w,k) for w,k,valid,alt in decisions if valid and k!=alt)
        for label,v in views.items():
            p[label]=summarize(v,actions,live,requested if label=='complete' else Counter(),all_actions)
        for row in p['complete']['top']:
            key = row['worker'],row['goal']
            row.update(same_under_swap=same[key],changed_under_swap=different[key])
    return p


def main():
    specs = [read(ROOT/run/'task/benchmark.json') for run in RUNS.values()]
    assert all(s['contracts']==specs[0]['contracts'] and s['base_import']==specs[0]['base_import'] for s in specs)
    hard = set(read(Path('docs/pm-v5/reuse-audit/historical_groups.json'))['groups']['both'])
    result = {name:audit(run,hard) for name,run in RUNS.items()}
    baseline = set(result['baseline']['selected_ids'])
    for name,p in result.items():
        ids = set(p['selected_ids'])
        p.update(common=len(ids&baseline),only_baseline=sorted(baseline-ids),only_run=sorted(ids-baseline))
        print(name,p['counts'],p['first_s'],p['attempted'],p['submitted'],p['hard_attempted'],p['hard_pass'],p['common'],p['probes'],p['recorded_usage'])
        for label in ('complete','explore'):
            if label in p:
                print(label,{k:v for k,v in p[label].items() if k!='top'})
                print(p[label]['top'][:3])
    Path('docs/pm-v5/head-planning/repetition.json').write_text(json.dumps(result,indent=2)+'\n')


if __name__=='__main__':
    main()
