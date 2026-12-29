"""Read-only half-hour campaign summary. Run with one or more campaign roots."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
import math
from pathlib import Path


def records(path):
    with path.open('rb') as stream:
        for line in stream:
            if line.endswith(b'\n'):
                yield json.loads(line)


def percentile(values, fraction):
    if values:
        return sorted(values)[math.ceil(len(values)*fraction)-1]


def summarize(root):
    log = root/'log'
    status = json.loads((log/'status.json').read_bytes())
    start = datetime.fromisoformat(status['started_at']).timestamp()
    first = datetime.fromisoformat(status.get('original_started_at', status['started_at'])).timestamp()
    prior = status.get('consumed_seconds', 0)
    duration = status.get('generation_seconds', status['budget_seconds'] - status['remaining_seconds'])
    rows = [Counter() for _ in range(math.ceil(duration/1800))]
    data = defaultdict(list)
    threads = defaultdict(set)
    thread_inputs = defaultdict(list)
    usage = defaultdict(Counter)
    timings = defaultdict(list)
    probe = defaultdict(Counter)
    last_lane = {}
    submitted = {}
    loaded = set()
    gate_pressure = {}
    count = Counter()
    checked = set()
    seen = set()
    gates = []
    selected = set()
    targets = defaultdict(Counter)
    for contract in json.loads((root/'task/benchmark.json').read_bytes())['contracts']:
        targets[contract['id']] = Counter()

    segments = [(datetime.fromisoformat(t).timestamp(),n) for t,n in status.get('segments',[])]
    if not segments or segments[0][1]:
        segments = ([(first,0)] if prior else []) + [(start,prior)]
    spans = [(t,n,segments[j+1][1] if j+1<len(segments) else duration)
             for j,(t,n) in enumerate(segments)]

    def live_time(ts):
        for t,n,limit in reversed(spans):
            if ts>=t:
                elapsed = ts-t+n
                return elapsed if n<=elapsed<limit else None

    def bucket(ts):
        elapsed = live_time(ts)
        if elapsed is not None:
            return int(elapsed//1800)

    for e in records(log/'metrics/events.jsonl'):
        ts = e.get('timestamp')
        i = bucket(ts) if ts is not None else None
        if i is None:
            continue
        r = rows[i]
        if e['kind'] == 'response_usage':
            key = e.get('response_id') or e['event_id']
            if key in seen:
                continue
            seen.add(key)
            u = e.get('usage') or {}
            if u.get('input_tokens') is None:
                continue
            n = u['input_tokens']
            tid = e.get('thread_id') or 'unknown'
            thread_inputs[tid].append(n)
            usage[tid]['input'] += n
            for field in ('cached_input_tokens','output_tokens'):
                if u.get(field) is None:
                    usage[tid]['missing_'+field] += 1
                else:
                    usage[tid][field] += u[field]
            if u.get('cached_input_tokens') is not None:
                usage[tid]['uncached_input_tokens'] += n-u['cached_input_tokens']
            data[i].append(n)
            threads[i].add(e.get('thread_id'))
            r['responses'] += 1
            r['input'] += n
            r['cached'] += u.get('cached_input_tokens') or 0
            r['over100k'] += n >= 100000
        elif e['kind'] == 'resources':
            cg = e['cgroup']
            for field, label in [('memory.current','sample_max_gib'), ('memory.peak','peak_to_date_gib')]:
                if field in cg:
                    r[label] = max(r[label], round(int(cg[field])/2**30, 3))
            events = dict(x.split() for x in cg.get('memory.events','').splitlines())
            r['oom_kill_to_date'] = max(r['oom_kill_to_date'], int(events.get('oom_kill',0)))
        elif e['kind'] in ('reconnect_observed','usage_missing','supervisor_incident'):
            r[e['kind']] += 1

    reconstruction = Counter()
    for e in records(root/'work/state/timeline.jsonl'):
        ts = e['utc_ns']/1e9
        i = bucket(ts)
        if i is None:
            continue
        r = rows[i]
        k = e['event_type']
        if e.get('agent_id')=='reconstruction' and k not in ('gate_acquired','gate_released'):
            reconstruction[k] += 1
            if k in ('native_finished','probe_finished'):
                reconstruction[k+'_s'] += e.get('seconds') or 0
            continue
        if k == 'job_submitted':
            submitted[e['job_id']] = live_time(ts)
        elif k == 'resident_started' or (k == 'gate_acquired' and e.get('service')=='cold'):
            if e.get('job_id') in submitted:
                timings['submission_to_execution'].append(live_time(ts)-submitted.pop(e['job_id']))
        elif k == 'memory_pressure':
            gate_pressure[e['gate_id']] = 'pending'
        elif k == 'reload_sample':
            count['reload_samples'] += 1
            count['upstream_loaded'] += len(e['loaded'])
            count['upstream_missing_time'] += sum(key not in e['seconds'] for key in e['loaded'])
            loaded.add(e['native_run_id'])
        elif k == 'retrieved':
            for obs in e.get('observations', []):
                if obs.get('negative_cache') in ('hit','stored','write_failed'):
                    count['negative_cache_'+obs['negative_cache']] += 1
        elif k == 'build_published':
            r['published'] = e['count']
            count['published'] = e['count']
        elif k in ('job_woken','resident_drain','build_deferred','resident_handoff','heap_forecast'):
            r[k] += 1
        elif k == 'selection_committed':
            selected.difference_update(e['removed'])
            selected.update(e['added'])
            r['net'] += len(e['added'])-len(e['removed'])
        elif k == 'native_finished':
            if e['operation'] == 'build':
                r['builds'] += 1
                if e.get('status')=='passed':
                    count['successful_cold_builds'] += 1
            else:
                r['checks'] += 1
                if e.get('sources_prepared') is False and e.get('infrastructure_error') == 'capacity_wait':
                    count['deferred_without_sources'] += 1
                if e.get('loaded') is not None:
                    checked.add(e.get('native_run_id'))
                count['dependency_seconds'] += e.get('dependency_seconds') or 0
                count['target_seconds'] += e.get('target_seconds') or 0
                status_name = e.get('status', 'unknown')
                r['check_'+status_name] += 1
                for key in e.get('target_ids') or ():
                    targets[key]['check_'+status_name] += 1
                r['resident'] += bool(e.get('resident'))
                r['loaded'] += len(e.get('loaded') or ())
                r['check_s'] += round(e.get('seconds') or 0)
            r['native_75'] += e.get('returncode') == 75
        elif k in ('gate_acquired','gate_released'):
            if k=='gate_released' and e['gate_id'] in gate_pressure:
                gate_pressure[e['gate_id']] = ('denied' if e.get('denied') else
                    'interrupted' if (e.get('returncode') or 0)<0 else 'admitted')
            if k == 'gate_released' and e.get('returncode') == 75:
                r['gate_75'] += 1
                r['denied_'+e.get('wait_reason','unknown')] += 1
            if e.get('slot') is not None:
                gates.append((ts,i,k,e['gate_id'],e['slot']))
        elif k == 'probe_acquired':
            category = 'long' if e.get('long_requested') else 'warm' if e.get('warm_prefix') else 'short'
            timings[category+'_wait'].append(e.get('wait_seconds') or 0)
            timings['all_wait'].append(e.get('wait_seconds') or 0)
            probe[category]['acquired'] += 1
            probe['lanes_acquired'][e.get('lane','unknown')] += 1
            r['probe_wait_s'] += round(e.get('wait_seconds') or 0, 3)
        elif k == 'probe_finished':
            r[k] += 1
            category = 'long' if e.get('long_requested') else 'warm' if e.get('warm_prefix') else 'short'
            item = probe[category]
            item['finished'] += 1
            item['timeouts'] += bool(e.get('ml_timeout'))
            item['hits'] += bool(e.get('resumed_segments'))
            if e.get("step_cache"):
                item["step_requested"] += 1
                if "commands_resumed" in e:
                    resumed = e["commands_resumed"]
                    item["step_measured"] += 1
                    item["step_hits"] += int(resumed > 0)
                    item["step_barriers"] += int("commands_barrier" in e)
                    item["step_output_barriers"] += int(bool(e.get("commands_output")))
                    item["commands_total"] += e["commands_total"]
                    item["commands_resumed"] += resumed
                    item["step_max_entries"] = max(item["step_max_entries"], e.get("commands_entries", 0))
                    r["probe_commands_resumed"] += resumed
                    timings["step_hit" if resumed else "step_miss"].append(e.get("seconds") or 0)
            item['prefix_s'] += e.get('prefix_seconds') or 0
            item['new_prefix_bytes'] += e.get('new_prefix_bytes') or 0
            item['missing_prefix_bytes'] += e.get('new_prefix_bytes') is None
            probe['lanes_finished'][e.get('lane','unknown')] += 1
            ctx = e.get('context_hash')
            if ctx and e.get('body_started'):
                if ctx in last_lane and last_lane[ctx]!=e.get('lane'):
                    item['switch_reload_bytes'] += e.get('new_prefix_bytes') or 0
                last_lane[ctx] = e.get('lane')
            timings[category+'_execute'].append(e.get('seconds') or 0)
            r['probe_s'] += round(e.get('seconds') or 0, 3)
            r['probe_timeouts'] += bool(e.get('ml_timeout'))
            r['probe_reused_prefix'] += bool(e.get('resumed_segments'))
            key = e.get('logical_target')
            if key in targets:
                targets[key]['probes'] += 1
                targets[key]['probe_s'] += round(e.get('seconds') or 0, 3)
                targets[key]['probe_'+str(e.get('probe_purpose'))] += 1
                targets[key]['probe_errors'] += e.get('status') == 'error'
                targets[key]['probe_timeouts'] += bool(e.get('ml_timeout'))
        elif k in ('job_preflight_wait','job_deferred','board_join','board_retire','board_need'):
            r[k] += 1
    # A killed wrapper may never release in the timeline. A fresh acquisition
    # of the same locked slot supersedes it. Discard the old segment on resume.
    active = {}
    current = None
    for ts,i,k,key,slot in sorted(gates):
        segment = max(t for t,_ in segments if t<=ts)
        if segment!=current:
            active.clear()
            current = segment
        if k == 'gate_acquired':
            active[slot] = key
        elif active.get(slot) == key:
            del active[slot]
        rows[i]['max_gate_at_event'] = max(rows[i]['max_gate_at_event'],len(active))

    total = 0
    for i,r in enumerate(rows):
        total += r['net']
        for key in ('probe_s','probe_wait_s'):
            if key in r:
                r[key] = round(r[key], 2)
        r['end_s'] = min((i+1)*1800,duration)
        r['selected'] = total
        r['responding_threads'] = len(threads[i]-{None})
        if data[i]:
            r['p95'] = percentile(data[i],.95)
    values = [v for a in data.values() for v in a]
    unresolved = {}
    for key, counts in targets.items():
        if key not in selected:
            if 'probe_s' in counts:
                counts['probe_s'] = round(counts['probe_s'], 2)
            unresolved[key] = counts
    count['missing_reload_samples'] = len(checked-loaded)
    for item in probe.values():
        if item.get('missing_prefix_bytes') and item['missing_prefix_bytes']==item['finished']:
            item['new_prefix_bytes'] = item['switch_reload_bytes'] = None
    for tid,inputs in thread_inputs.items():
        usage[tid].update(dict(responses=len(inputs),p50=percentile(inputs,.5),p95=percentile(inputs,.95)))
    distribution = {k:dict(p50=percentile(v,.5),p95=percentile(v,.95),maximum=max(v),total=sum(v))
                    for k,v in timings.items()}
    return dict(reconstruction=reconstruction,recovery_charged_seconds=status.get('recovery_charged_seconds'),
                generation_seconds=duration, validation_seconds=status.get('validation_seconds'),
                validation_status=status.get('validation_status'), end_to_end_seconds=status.get('end_to_end_seconds'),
                final_built_targets=status.get('built_targets'),
                measurements=count,probe=probe,timings=distribution,thread_usage=usage,
                pressure=Counter(gate_pressure.values()),unresolved=unresolved, run=root.name, seconds=duration, selected=total, status_selected=status['selected_targets'],
                agent_limit=status['agent_threads'], slots=status['native_slots'],
                status=status['status'], responses=len(values), p50=percentile(values,.5),
                p95=percentile(values,.95), maximum=max(values,default=None), half_hours=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('roots', nargs='+', type=Path)
    print(json.dumps([summarize(root) for root in parser.parse_args().roots], indent=2))

