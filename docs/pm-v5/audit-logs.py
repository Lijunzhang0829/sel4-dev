"""Read-only review of historical v5 and Codex runs. Emits aggregates only."""
import argparse
import collections
import datetime
import json
from pathlib import Path

def rows(path):
    with path.open('rb') as src:
        for line in src:
            if line.strip():
                yield json.loads(line)

def read(path):
    return json.loads(path.read_bytes())

def audit(root, sessions=None):
    log = root/'log'
    state = root/'work/state/refine'
    events = list(rows(log/'metrics/events.jsonl'))
    assert all(e['run_id'] == root.name for e in events)
    starts = sorted((x for x in events if x['kind']=='invocation_started'), key=lambda x:x['timestamp'])
    usage = [x for x in events if x['kind']=='response_usage']
    by_id = {x['response_id']:x['usage'] for x in usage}
    assert len(usage)==len(by_id)
    intervals = collections.Counter()
    for x in usage:
        owner = next((s['invocation_id'] for s in reversed(starts) if s['timestamp']<=x['timestamp']), None)
        if owner!=x.get('invocation_id'):
            intervals['responses']+=1
            intervals['tokens']+=x['usage']['total_tokens']
    raw = {}
    if sessions:
        for file in sessions.rglob('*.jsonl'):
            for x in rows(file):
                if x['type']=='token_usage_record':
                    p=x['payload']
                    rid=p['response_id']
                    assert raw.setdefault(rid,p['usage'])==p['usage']
        assert raw
    checks=list(rows(state/'checks.jsonl'))
    passed=set()
    builds=[]
    selection=read(log/'cutoff/selected.json')
    for x in checks:
        if x['status']!='passed':
            continue
        if x['operation']=='build':
            m=read(state/'runs'/x['run']/'manifest.json')
            if all(selection.get(k)==v for k,v in m['inputs'].items()):
                builds.append(len(m['inputs']))
        elif x['operation'] in ('check','check-batch'):
            passed.update(x.get('targets') or [x['target']])
    probes=[x for f in (root/'work').rglob('*.jsonl') if f.name in ('probes.jsonl','attempts.jsonl')
            for x in rows(f) if x.get('status')!='running']
    summaries=[read(f) for f in log.glob('usage-*.json')]
    result=read(log/'result.json')
    return dict(run=root.name, response_ids=len(by_id),
        ledger_tokens=sum(x['total_tokens'] for x in by_id.values()),
        usage_summary_known_tokens=sum(x['usage']['total_tokens'] for x in summaries if x['usage']['total_tokens'] is not None),
        unknown_summaries=sum(x['usage']['total_tokens'] is None for x in summaries),
        unknown_tail=any(x['unreported_usage_possible'] for x in summaries),
        session_diff=None if not sessions else dict(only_session=len(raw.keys()-by_id.keys()),
          only_ledger=len(by_id.keys()-raw.keys()), usage_mismatch=sum(
            any(raw[k].get(f)!=by_id[k].get(f) for f in ('input_tokens','cached_input_tokens','output_tokens','total_tokens'))
            for k in raw.keys() & by_id.keys())),
        timing_attribution_mismatch=dict(intervals),
        invocation_starts_without_source=sum('source' not in e for e in starts),
        cli_error_rows=sum(x['type']=='error' for f in log.glob('events-*.jsonl') for x in rows(f)),
        probes=len(probes), probes_with_queue_fields=sum('queued' in x or 'wait_seconds' in x for x in probes),
        native_starts=sum(x['status']=='running' for x in checks),
        native_with_thread=sum('thread_id' in x for x in checks if x['status']=='running'),
        passed=len(passed), selected=len(selection), max_compatible_build=max(builds,default=0),
        supervisor_froze_build=result['frozen_built_snapshot'])

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('reports',type=Path,nargs='+')
    parser.add_argument('--sessions',type=Path,nargs='+')
    args=parser.parse_args()
    sources=args.sessions or [None]*len(args.reports)
    if len(sources)!=len(args.reports):
        parser.error('Supply one isolated sessions directory per report in the same order')
    print(json.dumps([audit(r,s) for r,s in zip(args.reports,sources)],indent=2))

