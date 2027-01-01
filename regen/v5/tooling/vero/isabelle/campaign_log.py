"""Supervisor-only monitoring. Export metadata without copying model transcripts."""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import time

from .telemetry import TOKEN_FIELDS, normalize_usage
from .response_usage import reconcile_usage
from .usage_audit import agent_labels, breakdown, compare_sessions


DEFAULT_HEAP_POLICY = dict(max_count=3, max_gib=8.0, min_reuse=3)


def heap_policy(previous):
    defaults = DEFAULT_HEAP_POLICY
    current = dict(max_count=int(os.getenv("PM_HEAP_MAX_COUNT", defaults["max_count"])),
                   max_gib=float(os.getenv("PM_HEAP_MAX_GIB", defaults["max_gib"])),
                   min_reuse=int(os.getenv("PM_HEAP_MIN_REUSE", defaults["min_reuse"])))
    if min(current["max_count"], current["min_reuse"], int(current["max_gib"] * 2**30)) < 1:
        raise ValueError("Invalid heap policy")
    if previous is not None and previous.get("heap_policy", defaults) != current:
        raise ValueError("Heap policy differs from campaign checkpoint")
    return current


def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()


def hashed(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def dump(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, sort_keys=True, indent=2)+'\n')
    tmp.replace(path)


def lines(path):
    if path.is_file() and not path.is_symlink():
        with path.open('rb') as f:
            for line in f:
                try:
                    value = json.loads(line)
                    yield value if isinstance(value,dict) else {"torn":True}
                except (ValueError, UnicodeError):
                    yield {'torn': True}


def limits(names):
    result = {}
    for name in names:
        path = Path('/sys/fs/cgroup')/name
        if path.is_file():
            result[name] = path.read_text().strip()
    return result


def sample(log, identity):
    fs = {}
    for mount in ('/log','/work','/agent-home'):
        stat = os.statvfs(mount)
        fs[mount] = dict(free_bytes=stat.f_bavail*stat.f_frsize, free_inodes=stat.f_favail)
    log.emit('resources', invocation_id=identity, monotonic_ns=time.monotonic_ns(),
             filesystems=fs, cgroup=limits(['cpu.stat','memory.current','memory.events',
                                           'memory.peak','memory.stat','pids.current']))


def environment(folder, common):
    tools = ['pm','manager.py','probe_manager.py','schedule.py','heaps.py','routing.py','health.py','pmtrace.py','native.py',
             'board.py','theory_graph.py','assistance.py','statements.py','usage_examples.py','foundation.py','export_facts.ML',
             'prepare_facts.py','proof_library.py','live_facts.py','retirement.py',
             'knowledge_events.py','reuse_extension.py',
             'probe','probe-server','probe.ML','batch.ML','resident.ML']
    files = [Path('/work')/f for f in tools]
    files += [p for p in Path('/task').rglob('*') if p.is_file()]
    files += list(Path('/internal/tooling').rglob('*.py'))
    files += [p for p in Path('/parent-heaps').glob('*/*') if p.is_file() and not p.suffix]
    files += [Path('/workspace/verification/isabelle/bin/isabelle'),Path('/semantic-base/ROOT')]
    files += [p for p in Path('/semantic-base').rglob('*.thy')]
    files += [folder/'toolchain.txt',Path('/agent-home/.isabelle/etc/settings')]
    runtime = Path('/runtime/codex')
    digests = {str(p):sha(p) for p in files if p.is_file() and not p.is_symlink()}
    if runtime.is_file():
        digests[str(runtime)] = sha(runtime)
    return dict(config=common, image_digest=os.getenv('PM_IMAGE_DIGEST'),
                source_revision=os.getenv('PM_REVISION'), machine=os.uname().machine,
                cpu_affinity=sorted(os.sched_getaffinity(0)),
                limits=limits(['cpu.max','memory.max','memory.swap.max','pids.max']),
                toolchain=(folder/'toolchain.txt').read_text().splitlines(),
                files=digests)


def compare(left, right):
    def shared(manifest):
        conf = {k:v for k,v in manifest['config'].items()
                if k not in ('run_id','started_at','deadline_at')}
        files = {k:v for k,v in manifest['files'].items()
                 if k not in ('/task/PROMPT.md','/task/CONTINUE.txt')}
        return {**manifest, 'files':files, 'config':conf}
    a,b = shared(left),shared(right)
    return sorted(k for k in a.keys() | b.keys() if a.get(k)!=b.get(k))


def network_events(log, folder, number, identity):
    # Reconnect notices are observations. Never infer downtime from a silent model.
    for path in [folder/f'events-{number:04d}.jsonl',folder/f'stderr-{number:04d}.log']:
        if not path.exists():
            continue
        counts = Counter()
        with path.open('rb') as stream:
            for line in stream:
                if path.suffix=='.jsonl':
                    try:
                        event=json.loads(line)
                    except ValueError:
                        counts['torn']+=1
                        continue
                    if event.get('type') not in ('error','turn.failed'):
                        continue
                    line=str(event.get('message',event.get('error',''))).encode()
                msg=line.lower()
                for pattern,kind in [(b'refresh available models','model_list'),
                                     (b'reconnect','reconnect'),(b'rate limit','rate_limit'),
                                     (b'websocket','websocket'),(b'timed out','timeout'),
                                     (b'connection failed','connection')]:
                    if pattern in msg:
                        counts[kind]+=1
                        break
                else:
                    if path.suffix=='.jsonl':
                        counts['other_error']+=1
        log.emit('transport_summary', invocation_id=identity, source_file=path.name, counts=counts)


def audit_timeline(events, selection, campaign, native_slots=4, *, require_plan=True):
    issues = Counter()
    ids, committed, slots, active = set(),set(),{},set()
    state = {}
    builds = {}
    plans = []
    prepared = set()
    revision = 0
    peak = 0
    starts = {'gate_queued':('gate_id','gate_released'), 'native_started':('native_run_id','native_finished'),
              'probe_queued':('probe_id','probe_finished'), 'job_submitted':('job_id','job_finished')}
    ends = {end:key for key,end in starts.values()}
    for e in events:
        if e.get('torn'):
            issues['torn']+=1
            continue
        if not all(e.get(k) for k in ('event_type','campaign_id','event_id')):
            issues['invalid_record']+=1
            continue
        kind=e['event_type']
        if e['campaign_id']!=campaign:
            issues['foreign_campaign']+=1
        if e['event_id'] in ids:
            issues['duplicate_event']+=1
        ids.add(e['event_id'])
        if kind == "board_plan" and e.get("scope")=="refine":
            plans.append(e["plan_hash"])
        if kind == "selection_prepared":
            prepared.add(e["tx_id"])
        if kind in ("selection_committed","selection_aborted"):
            prepared.discard(e["tx_id"])
        if kind == "native_started" and e.get("scope")=="refine" and e["operation"]=="build":
            builds[e["native_run_id"]] = None
        if kind == "context_ready" and e.get("native_run_id") in builds:
            builds[e["native_run_id"]] = e["versions"]
        if kind in starts:
            key,end=starts[kind]
            active.add((end,e[key]))
        if kind in ends:
            pair=(kind,e[ends[kind]])
            if pair not in active:
                issues['missing_start']+=1
            active.discard(pair)
        if kind=="container_restarted":
            # Locks cannot survive the old container. Retain missing releases as unfinished.
            slots.clear()
        if kind=='gate_acquired':
            if e.get('native_slots',native_slots)!=native_slots:
                issues['slot_budget_mismatch']+=1
            if e['slot'] in slots or not 1<=e['slot']<=native_slots:
                issues['slot_conflict']+=1
            slots[e['slot']]=e['gate_id']
            peak=max(peak,len(slots))
        if kind=='gate_released' and not e.get('denied') and slots.pop(e['slot'],None)!=e['gate_id']:
            issues['slot_mismatch']+=1
        if kind=='selection_committed' and e['scope']=='refine' and e['tx_id'] not in committed:
            committed.add(e['tx_id'])
            revision+=1
            if e['selection_seq']!=revision:
                issues['selection_gap']+=1
            for k in e['removed']:
                state.pop(k,None)
            state.update(e['versions'])
    passed = [builds[e['native_run_id']] for e in events if e.get('event_type')=='native_finished'
              and e.get('status')=='passed' and builds.get(e.get('native_run_id')) is not None]
    if len(plans)!=int(require_plan):
        issues["initial_plan"]+=1
    if prepared:
        issues['pending_selection']+=len(prepared)
    if state!={k:hashed(v) for k,v in selection.items()}:
        issues['selection_mismatch']+=1
    return dict(issues=issues, plan_hashes=plans,
                historical_best=max(map(len,passed),default=0),
                compatible_best=max((len(b) for b in passed if b.items()<=state.items()),default=0),
                peak_slots=peak, selection_commits=revision,
                unfinished=Counter(k for k,_ in active), open_slots=sorted(slots),
                counts=Counter(x.get('event_type','torn') for x in events),
                unidentified=Counter(x.get('event_type') for x in events
                    if x.get('event_type') in starts and not (x.get('agent_id') or x.get('thread_id'))))


def finalize(log, folder, home, state, deadline):
    recovery = reconcile_usage(log, codex_home=home)
    rows = log.events()
    projection = list(lines(log.directory/'events.jsonl'))
    projected = {x.get('event_id'):x for x in projection}
    projection_ok = len(rows)==len(projection) and all(projected.get(x['event_id'])==x for x in rows)
    responses = {x['response_id']:x for x in rows if x['kind']=='response_usage'}
    if len(responses)!=recovery['total_response_events']:
        raise ValueError('duplicate response identity')
    starts = sorted((x["timestamp"],x["invocation_id"]) for x in rows if x["kind"]=="invocation_started")
    mismatched = []
    for row in responses.values():
        window = next((i for t,i in reversed(starts) if t<=row["timestamp"]),None)
        if row.get("invocation_id") != window:
            mismatched.append(row["response_id"])
    raw = {}
    broken = 0
    for subdir in ('sessions','archived_sessions'):
        base=home/subdir
        if base.is_symlink():
            broken+=1
            continue
        for file in base.rglob('*.jsonl'):
            for x in lines(file):
                if x.get('torn'):
                    broken+=1
                if x.get('type')!='token_usage_record':
                    continue
                p=x.get('payload')
                try:
                    rid=p.get('response_id')
                    usage=normalize_usage(p.get('usage'))
                except (AttributeError, TypeError, ValueError):
                    broken+=1
                    continue
                if not rid or raw.setdefault(rid,usage)!=usage:
                    broken+=1
    fields=(*TOKEN_FIELDS,'total_tokens')
    def totals(records):
        records=list(records)
        result={}
        for key in fields:
            known=[x['usage'][key] for x in records if (x.get('usage') or {}).get(key) is not None]
            result[key]=sum(known) if known else None
        return result
    diff = compare_sessions(responses, raw, broken)
    detail = breakdown(rows, session_diff=diff, projection_ok=projection_ok,
                       recovery=recovery['invocations'])
    unknown = not detail['usage_complete']
    events=[] if state.parent.is_symlink() else list(lines(state.parent/'timeline.jsonl'))
    dump(folder/'usage-audit.json', dict(campaign_id=log.run_id, observed_agents=agent_labels(events,log.run_id), **detail))
    report=dict(campaign_id=log.run_id, known_usage=detail['known_usage'], responses=len(responses),
                issues=detail['issues'], missing_fields=detail['missing_fields'],
                cache_split_complete=detail['cache_split_complete'],
                after_deadline=totals(x for x in responses.values() if x['timestamp']>deadline),
                before_deadline=totals(x for x in responses.values() if x['timestamp']<=deadline),
                by_thread={t:totals(x for x in responses.values() if (x.get('thread_id') or 'unknown')==t)
                           for t in {x.get('thread_id') or 'unknown' for x in responses.values()}},
                unreported_usage_possible=unknown, usage_complete=not unknown)
    dump(folder/'campaign-usage.json',report)
    dump(folder/'reconciliation.json',dict(**recovery,session_diff=diff,projection_ok=projection_ok))
    dump(folder/'session-usage.json',raw)
    with (folder/'accounting.jsonl').open('w') as stream:
        for x in rows:
            print(json.dumps({k:v for k,v in x.items() if k!='source'}),file=stream)
    selection=folder/'cutoff/selected.json'
    audit=audit_timeline(events,json.loads(selection.read_bytes()) if selection.exists() else {},log.run_id,
                         int(os.environ.get("PM_NATIVE_SLOTS","4")),
                         require_plan=not Path("/task/verification-only").is_file())
    if not events:
        audit["issues"]["empty_timeline"]+=1
    if state.parent.is_symlink():
        audit["issues"]["unsafe_state_path"]+=1
    audit.update(invocation_window_mismatches=mismatched, session_diff=diff, projection_ok=projection_ok, unknown_tail=unknown)
    dump(folder/'integrity.json',audit)
    return report,audit



class Transport:
    """Summarize consecutive CLI reconnect notices without storing message text."""
    def __init__(self, log, identity, path):
        self.log, self.identity, self.path = log, identity, path
        self.offset = 0
        self.count = 0

    def poll(self, final=False):
        with self.path.open("rb") as stream:
            stream.seek(self.offset)
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                self.offset += len(line)
                try:
                    x=json.loads(line)
                except ValueError:
                    continue
                kind=x.get("type")
                if kind=="error" and "reconnect" in str(x.get("message","")).lower():
                    if not self.count:
                        self.start=time.monotonic_ns()
                        self.log.emit("reconnect_observed", invocation_id=self.identity,
                                      monotonic_ns=self.start, offset=self.offset)
                    self.count+=1
                if kind=="turn.completed" and self.count:
                    self.close("turn_completed")
                item=x.get("item") or {}
                if kind=="item.completed" and item.get("type")=="collab_tool_call":
                    self.log.emit("collaboration", invocation_id=self.identity, offset=self.offset,
                                  tool=item.get("tool"), status=item.get("status"),
                                  sender=item.get("sender_thread_id"), receivers=item.get("receiver_thread_ids"))
        if final and self.count:
            self.close("unknown")

    def close(self, evidence):
        self.log.emit("reconnect_boundary", invocation_id=self.identity, notices=self.count,
                      start_observed_ns=self.start, end_observed_ns=time.monotonic_ns(), evidence=evidence)
        self.count=0

def pair_differences(left, right):
    diff = compare(left, right)
    for key in ("image_digest", "source_revision"):
        if not left.get(key) or not right.get(key):
            diff.append("missing_"+key)
    for manifest in (left,right):
        files = manifest["files"]
        if not any(f.startswith("/parent-heaps/") and f.endswith("/Semantic_Base") for f in files):
            diff.append("missing_heap")
        if not {"/task/benchmark.json","/work/pm","/runtime/codex"} <= files.keys():
            diff.append("missing_tools")
    return sorted(set(diff))


def recovery_index(state):
    # Only metadata crosses the supervisor archive boundary. The image itself
    # is checked against its archived digest by native.checkpoint on loading.
    index = {}
    objects = {}
    for path in (state/'runs').glob('*/heap/*/PM_Warm'):
        folder = path.parents[2]
        if (not path.is_file() or not folder.resolve().is_relative_to(state.resolve())
                or not (folder/'result.json').is_file()):
            continue
        if path.is_symlink():
            if len(state.parents)<3 or path.resolve().parent!=state.parents[2]/'log/heap-objects':
                continue
        elif not path.resolve().is_relative_to(state.resolve()):
            continue
        names = ['result.json','manifest.json']
        if (folder/'recovery.json').is_file():
            names.append('recovery.json')
        if all((folder/n).is_file() and not (folder/n).is_symlink() for n in names):
            index[folder.name] = {n:sha(folder/n) for n in names}
            try:
                meta = json.loads((folder/('recovery.json' if 'recovery.json' in names else 'result.json')).read_bytes())
                digest = meta.get('heap_sha256','')
                if (isinstance(digest,str) and len(digest)==64
                        and all(c in '0123456789abcdef' for c in digest)
                        and (not path.is_symlink() or path.resolve().name==digest)):
                    objects[folder.name] = dict(sha256=digest,platform=path.parent.name)
            except (ValueError,AttributeError):
                continue
    probes = {}
    for lane in state.parent.glob('probe*'):
        p = lane/'prefixes.json'
        if p.is_file() and not p.is_symlink() and not lane.is_symlink():
            probes[lane.name] = sha(p)
    return dict(heaps=index,probes=probes,objects=objects)


def checkpoint_files(state, codex):
    # Bind a resumable queue and board to the same stopped thread transcripts.
    evidence = {}
    for directory,base,patterns in [('state',state,('board.json','selected.json','jobs/*.json')),
                                    ('codex',codex,('sessions/**/*.jsonl','archived_sessions/**/*.jsonl'))]:
        for pattern in patterns:
            for path in base.glob(pattern):
                if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(base.resolve()):
                    evidence[directory+'/'+str(path.relative_to(base))] = sha(path)
    return evidence


def verify_archive(root):
    index = json.loads((root/"archive.json").read_bytes())
    errors = []
    for key in {"accounting.jsonl","session-usage.json","campaign-usage.json","integrity.json",
                "environment-manifest.json","environment-end.json","reconciliation.json","result.json"}-index.keys():
        errors.append("missing:"+key)
    if 'result.json' in index and (root/'result.json').is_file():
        try:
            result = json.loads((root/'result.json').read_bytes())
            if 'recovery_charged_seconds' in result and 'recovery-index.json' not in index:
                errors.append('missing:recovery-index.json')
            if 'reconstruction.json' in index and 'recovery_charged_seconds' in result:
                recovery = json.loads((root/'reconstruction.json').read_bytes())
                receipt = recovery['receipt']
                if (recovery['status']!='reconstruction_verified'
                        or receipt['targets']!=receipt['pinned']+receipt['rechecked']
                        or receipt['targets']!=recovery['selected_targets']
                        or recovery['charged_seconds']+recovery['consumed_before']!=result['consumed_seconds']
                        or recovery['remaining_seconds']+result['consumed_seconds']!=result['budget_seconds']
                        or not 0<=recovery['charged_seconds']<=result['recovery_charged_seconds']):
                    errors.append('reconstruction')
            if result.get('validation_status', 'not_started') != 'not_started':
                validation = json.loads((root/'validation.json').read_bytes())
                if ('validation.json' not in index or validation['status'] != result['validation_status']
                        or validation['seconds'] != result['validation_seconds']):
                    errors.append('validation')
                if validation['status'] == 'passed':
                    receipt = json.loads((root/'cutoff/result.json').read_bytes())
                    if (not {'cutoff/result.json','cutoff/selected.json','cutoff/built-selection.json'} <= index.keys()
                            or validation['selection_sha256'] != index['cutoff/selected.json']
                            or receipt['run'] != validation['native_run_id']
                            or receipt['status'] != 'passed' or receipt['operation'] != 'build'
                            or result['built_targets'] != result['targets']
                            or result['selected_targets'] != result['targets']
                            or json.loads((root/'cutoff/selected.json').read_bytes()) !=
                               json.loads((root/'cutoff/built-selection.json').read_bytes())):
                        errors.append('validation-snapshot')
            if ('validation_status' in result and result.get('status') == 'full_submission_ready_for_audit'
                    and result['validation_status'] != 'passed'):
                errors.append('validation-missing')
            if result.get('status')=='quota_exhausted':
                checkpoint = json.loads((root/'quota-checkpoint.json').read_bytes())
                if ('quota-checkpoint.json' not in index or checkpoint.get('phase')!='checkpointed'
                        or 'pending.json' not in index or not isinstance(checkpoint.get('files'),dict)):
                    errors.append('quota-checkpoint')
                drain = json.loads((root/'quota-drain.json').read_bytes())
                if ('quota-drain.json' not in index or drain.get('charged') is not True or
                        drain.get('stop_reason')!='quota_exhausted' or
                        not 0 <= drain['elapsed_s'] <= drain['active_seconds'] <= result['consumed_total_seconds']):
                    errors.append('quota-drain')
        except (OSError,ValueError,KeyError,TypeError,AttributeError):
            errors.append('invalid-result-or-drain')
    for key, digest in index.items():
        p = root/key
        if (not p.resolve().is_relative_to(root.resolve()) or p.is_symlink() or
                not p.is_file() or sha(p)!=digest):
            errors.append(key)
    return sorted(errors)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Check one campaign archive or compare two archived environments.")
    parser.add_argument("first",type=Path)
    parser.add_argument("second",type=Path,nargs="?")
    args = parser.parse_args()
    roots = [p for p in (args.first,args.second) if p]
    errors = {str(p):verify_archive(p) for p in roots}
    if len(roots)==2 and not any(errors.values()):
        errors["environment"] = pair_differences(*(json.loads((p/"environment-manifest.json").read_bytes())
                                                   for p in roots))
        plans = [json.loads((p/"integrity.json").read_bytes())["plan_hashes"] for p in roots]
        expected = [int("/task/verification-only" not in
                        json.loads((p/"environment-manifest.json").read_bytes())["files"]) for p in roots]
        if plans[0]!=plans[1] or list(map(len, plans)) != expected:
            errors["plan"] = ["missing or different initial allocation"]
        for p in roots:
            result = json.loads((p/"result.json").read_bytes())
            if result.get("log_integrity")!="ok":
                errors[str(p)].append("log_integrity requires review")
    print(json.dumps(errors,indent=2))
    raise SystemExit(int(any(errors.values())))
