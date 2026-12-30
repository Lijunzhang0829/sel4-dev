"""Stage a new continuation from a stopped v5 container. Never start the model here."""
import argparse
import errno
import os
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid

from .tooling.vero.isabelle.campaign_log import checkpoint_files

from .tooling.vero.isabelle.campaign_log import DEFAULT_HEAP_POLICY, hashed, audit_timeline, lines, sha, verify_archive


def read(path):
    return json.loads(path.read_bytes())


def check(condition, message):
    if not condition:
        raise ValueError(message)


def confirmed_targets(inputs, selected, targets):
    """Check each root against its own original dependency closure."""
    confirmed = set()
    for root in targets:
        pending, seen = [root], set()
        while pending:
            key = pending.pop()
            if key in seen:
                continue
            item = inputs.get(key)
            if item is None or selected.get(key) != item:
                break
            seen.add(key)
            pending.extend(item['imports'])
            for library in item.get('libraries', []):
                pending.extend(library['imports'])
        else:
            confirmed.add(root)
    return confirmed


def verify(root, source, run):
    state = root/'work/state/refine'
    selected = read(state/'selected.json')
    check(selected == read(source/'log/cutoff/selected.json'), 'Cutoff mismatch')
    timeline = root/'work/state/timeline.jsonl'
    check(sha(timeline) == sha(source/'log/timeline.jsonl'), 'Timeline changed since cutoff')
    events = list(lines(timeline))
    result = read(source/'log/result.json')
    require_plan = not (source/'task/verification-only').is_file()
    check(not audit_timeline(events, selected, run, result['native_slots'],
                             require_plan=require_plan)['issues'], 'Invalid selection timeline')
    bench = read(root/'task/benchmark.json')
    proofs = set()
    for e in events:
        if e['event_type'] != 'native_finished' or e['status'] not in ('passed', 'partial') or e['operation'] not in ('check','check-batch'):
            continue
        if e.get('scope') != 'refine':
            continue
        folder = state/'runs'/e['native_run_id']
        m = read(folder/'manifest.json')
        r = read(folder/'result.json')
        targets = e['target_ids']
        if e['status'] == 'partial':
            from .work.native import verified_subset
            targets = verified_subset(folder, r, m['inputs'])
            check(targets == e['verified'] == r['verified'] and r['targets'] == e['target_ids']
                  and r['subset_sha256'] == e['subset_sha256'],
                  'Partial verification mismatch')
        confirmed = confirmed_targets(m['inputs'], selected, targets)
        if not confirmed:
            continue
        check(r['status']==e['status'] and r['run']==folder.name and
              r['benchmark_id']==bench['benchmark_id'] and
              r['operation']==e['operation'] and r['target_ids']==e['target_ids'] and
              r.get('request_returncode',r.get('returncode'))==0 and
              set(e['target_ids']) <= m['inputs'].keys(), 'Invalid receipt')
        libs = {'Library_'+hashed(lib)+'.thy' for item in m['inputs'].values() for lib in item.get('libraries', [])}
        check(set(m['files']) == {'ROOT', *(f'Goal_{k}.thy' for k in m['inputs']), *libs}
              and all(not (folder/'repo'/k).is_symlink() and sha(folder/'repo'/k)==v
                      for k,v in m['files'].items()), 'Changed theory')
        proofs.update(confirmed)
    check(proofs==selected.keys(), 'Unconfirmed selected targets')
    check(all(set(v['imports']) <= proofs for v in selected.values()), 'Missing import')
    return len(proofs)


def retire_checkers(root, invocation):
    """Retire only copied process state, including lanes above the new slot limit."""
    state = root/'refine'
    check(not root.is_symlink() and not state.is_symlink(), 'Unsafe checker state')
    for lane in root.iterdir():
        if not re.fullmatch(r'probe(?:-long|-[1-9][0-9]*)?', lane.name):
            continue
        check(not lane.is_symlink() and lane.is_dir(), 'Unsafe probe lane')
        for name in ('generation', 'generation.tmp', 'request', 'stop', 'server.log', 'prefixes.json',
                     'loaded', 'managed', 'rotate.json'):
            path = lane/name
            if path.exists() or path.is_symlink():
                path.rename(lane/f'{name}.previous.{invocation}')
    for path in state.glob('service*.json'):
        if re.fullmatch(r'service(?:-[1-9][0-9]*)?\.json', path.name):
            path.rename(state/f'{path.stem}.previous.{invocation}.json')


def exact_files(root, manifest):
    files = {}
    for name, digest in manifest['files'].items():
        if not name.startswith(('/work/', '/task/', '/internal/tooling/')):
            continue
        rel = name.removeprefix('/internal').lstrip('/')
        path = root/rel
        check(path.resolve().is_relative_to(root.resolve()) and not path.is_symlink()
              and path.is_file() and sha(path) == digest, f'Changed frozen file: {rel}')
        files[rel] = digest
    check({'task/PROMPT.md', 'task/CONTINUE.txt', 'task/benchmark.json',
           'task/agent_harness_campaign.py', 'work/pm'} <= files.keys(), 'Incomplete frozen manifest')
    return files


def upgrade_lookup_prompt(text):
    """Upgrade instructions only on materialized current engines."""
    text = text.replace("Only the coordinator plans, delegates and builds.",
                        "Only the coordinator plans and delegates. The supervisor runs final validation.")
    text = text.replace("For partial snapshots use ./pm build --periodic in the background only at substantial milestones.",
                        "Only if PM_PERIODIC_BUILD=1 may the coordinator request ./pm build --periodic at substantial milestones.")
    text = text.replace("Schedule builds through the same pool. Once all targets are selected, run a fresh ./pm build and verify exact coverage.",
                        "Once all targets are selected, end the agent turn. The supervisor validates the frozen selection.")
    text = text.replace("then run ./pm build.", "then end the agent turn for supervisor validation.")
    text = text.replace("Use ./pm show ID for the statement.",
                        "Use ./pm show ID --statement for the goal and --declaration NAME to read an auxiliary lemma.")
    text = text.replace("Reuse an earlier receipt only within the same thread, target and version.",
                        "For a selected generated hit from another target use --from-target ORIGINAL_TARGET "
                        "on the same thread, role and version. Refresh scoped facts.")
    text = text.replace("Keep the original receipt if a later attempt on this thread and target uses",
                        "For a selected generated hit across targets use --from-target ORIGINAL_TARGET on "
                        "the same thread and role. Keep the receipt if a later attempt uses")
    return re.sub(r"^If a failed or unfinished proof or helper Probe[^\n]*\n"
                  r"fact, use \./pm find --from-probe [^\n]*\n"
                  r"(?:[^\n]*\n){0,8}?(?=For known names use \./pm find --fact )",
                  "", text, flags=re.M)


def stage_work(src, dst, recovery, *, exact=False):
    # The archive authenticates the metadata. native.checkpoint checks actual
    # bytes under its lease before Isabelle loads them, on every restore.
    objects = {}
    for run, entry in recovery.get('objects',{}).items():
        digest, platform = entry['sha256'], entry['platform']
        check(run in recovery['heaps'] and re.fullmatch('[0-9a-f]{32}',run)
              and re.fullmatch('[0-9a-f]{64}',digest)
              and re.fullmatch('[A-Za-z0-9_-][A-Za-z0-9._-]*',platform),
              'Invalid heap object binding')
        rel = Path('state/refine/runs')/run/'heap'/platform/'PM_Warm'
        objects[rel] = digest

    def ignore(folder, names):
        skip = {'__pycache__'}
        if not exact and Path(folder) == src/'work':
            skip.update(('knowledge_demand.py', 'knowledge_graph.py'))
        if 'PM_Warm' in names and Path(folder).relative_to(src/'work')/'PM_Warm' in objects:
            skip.add('PM_Warm')
        return skip

    shutil.copytree(src/'work',dst/'work',symlinks=True,ignore=ignore)
    store = dst/'log/heap-objects'
    transfer = {}
    for rel, digest in objects.items():
        origin = src/'work'/rel
        link = dst/'work'/rel
        # A previously staged digest remains addressable even if a service's
        # reference is lost. Do not follow arbitrary links out of the archive.
        obj = src/'log/heap-objects'/digest
        if obj.is_file() and obj.resolve()==obj:
            origin = obj
        if (not origin.is_file() or origin.resolve()!=origin or
                not link.parent.is_dir() or link.parent.resolve()!=link.parent):
            transfer[str(rel)] = 'unavailable'
            continue
        store.mkdir(exist_ok=True)
        target = store/digest
        if target.exists():
            method = 'deduplicated'
        else:
            method = 'hardlink'
            if origin.stat().st_mode & 0o222:
                method = 'copy'
            else:
                try:
                    os.link(origin,target,follow_symlinks=False)
                except OSError as exc:
                    if exc.errno not in (errno.EXDEV,errno.EPERM,errno.EACCES,errno.EMLINK,errno.EOPNOTSUPP):
                        raise
                    method = 'copy'
            if method=='copy':
                shutil.copyfile(origin,target)
                target.chmod(0o444)
        link.symlink_to(os.path.relpath(target,link.parent))
        transfer[str(rel)] = method
    return transfer


def stage(src, dst, arm, budget, policy, *, exact=False):
    old = src/'log'
    basic = '/task/verification-only' in read(old/'environment-manifest.json')['files']
    check(basic == (src/'task/verification-only').is_file(), 'Changed harness distribution')
    if basic:
        check(exact and arm == 'codex', 'Verification-only runs require exact Codex restore')
    result = read(old/'result.json')
    run = result['run_id']
    consumed = result.get('consumed_total_seconds',result['budget_seconds']-result['remaining_seconds'])
    if exact:
        manifest = read(old/'environment-manifest.json')
        check(budget == result['budget_seconds'] and policy == manifest['config']['checker_policy'],
              'Exact restore requires the original budget and policy')
        exact_files(src, manifest)
    quota_stop = False
    if exact and result['status'] == 'agent_error':
        last = old/f"events-{result['invocations']:04d}.jsonl"
        quota_stop = any(e.get('type') == 'turn.failed' and
                         'hit your usage limit' in str(e.get('error', {})).lower() for e in lines(last))
    check(quota_stop or result['status'] in {'budget_exhausted','interrupted','paused','storage_pressure',
                               'recovery_exhausted','resource_drift','quota_exhausted'}, 'Not a stopped checkpoint')
    check(0 < consumed < budget and not verify_archive(old), 'Archive or budget invalid')
    name = read(src/'log/resume.json').get('container',run) if (old/'resume.json').exists() else run
    prior = json.loads(subprocess.check_output(['docker','inspect',name]))[0]
    if exact:
        check(f'PM_ARM={arm}' in prior['Config']['Env'], 'Exact restore requires the original arm')
    mounts = {x['Destination']:Path(x['Source']) for x in prior['Mounts']}
    check(prior['State']['Status']=='exited' and mounts['/work']==src/'work' and
          mounts['/log']==old and prior['Image']==read(old/'environment-manifest.json')['image_digest'],
          'Container identity mismatch')
    check(not dst.exists() and not dst.is_relative_to(src), 'Use a separate new output directory')
    dst.mkdir(mode=0o700)
    log = dst/'log'
    log.mkdir()
    recovery = (read(old/'recovery-index.json') if 'recovery-index.json' in read(old/'archive.json')
                else {})
    if not exact and recovery and 'objects' not in recovery:
        # Upgrade the previous index format only when its metadata still
        # matches the hashes in the verified archive.
        from .tooling.vero.isabelle.campaign_log import recovery_index
        current = recovery_index(src/'work/state/refine')
        recovery['objects'] = {k:v for k,v in current['objects'].items()
                               if current['heaps'][k]==recovery['heaps'].get(k)}
    transfers = stage_work(src,dst,recovery,exact=exact)
    for key in ('task','tooling'):
        shutil.copytree(src/key,dst/key,symlinks=True,ignore=shutil.ignore_patterns('__pycache__'))
    home = dst/'agent-home'
    shutil.copytree(mounts['/agent-home']/'.codex',home/'.codex',symlinks=True,
                    ignore=shutil.ignore_patterns('auth.json','tmp','thread-writer-locks'))
    (dst/'home-location').write_text(str(home))
    for pattern in ('events-*.jsonl','stderr-*.log','usage-*.json'):
        for f in old.glob(pattern):
            shutil.copyfile(f,log/f.name)
    verified = verify(dst,src,run)
    state = dst/'work/state/refine'
    if result['status']=='quota_exhausted':
        check(checkpoint_files(state,home/'.codex')==read(old/'quota-checkpoint.json')['files'],
              'Quota checkpoint queue, board or thread history changed')
    retire_checkers(state.parent, result['invocations'])
    thread = next(e['thread_id'] for e in lines(log/'events-0001.jsonl') if e.get('type')=='thread.started')
    sessions = list((home/'.codex/sessions').rglob('*.jsonl'))
    check(any(thread in p.name for p in sessions), 'Original session missing')
    manifest = read(old/'environment-manifest.json')
    check(result.get("agent_threads",3) == manifest["config"].get("agent_threads",3), "Agent limit mismatch")
    original = manifest['files']
    heap_policy = manifest['config'].get('heap_policy', DEFAULT_HEAP_POLICY)
    check(result.get('heap_policy', heap_policy) == heap_policy, 'Heap policy mismatch')
    for k in ('/task/benchmark.json','/task/initial-plan.json','/task/theory-plan.json'):
        if k in original:
            check(sha(dst/k[1:]) == original[k], 'Changed fixed input')
    if exact:
        files = exact_files(dst, manifest)
        bound = {e['thread_id'] for e in lines(old/'metrics/events.jsonl')
                 if e['kind'] == 'invocation_thread'}
        check(all(any(tid in p.name for p in sessions) for tid in bound), 'Peer session missing')
    else:
        files = {}
        code = Path(__file__).resolve().parent
        for sub in ('work','task','tooling'):
            for p in (code/sub).rglob('*'):
                if not p.is_file() or '__pycache__' in p.parts or p.name in ('PROMPT.md','CONTINUE.txt'):
                    continue
                rel = p.relative_to(code)
                check(not (dst/rel).is_symlink(), 'Unexpected tool link')
                shutil.copy2(p, dst/rel)
                files[str(rel)] = sha(p)
        folder = dst/'task/prewarm'
        check(not folder.is_symlink(),'Unexpected recovery tool link')
        folder.mkdir(exist_ok=True)
        for name in ('start.py','load.py'):
            check(not (folder/name).is_symlink(),'Unexpected recovery tool link')
            shutil.copy2(code/'prewarm'/name,folder/name)
            files['task/prewarm/'+name] = sha(folder/name)
        prompt = dst/'task/PROMPT.md'
        text = upgrade_lookup_prompt(prompt.read_text()).replace('7200-second cutoff',f'{budget}-second cumulative active cutoff')
        text = text.replace(text.splitlines()[1], 'Keep the existing plan and ownership. Resume the existing agents within the configured limit. Do not run plan again.')
        text += '\nNever create new harnesses, schedulers, cache layers or proof automation. Use the supplied CLI only. '
        if arm=='proofmason':
            text += 'Use ./pm advise on recovery or queue pressure. Record decisions with ./pm note. '
        if policy=='fixed-cold':
            text += 'Use cold formal checks only. Never start serve or request --resident. '
            text += 'Stop idle services before large checks. '
        text = text.replace("Four gated native slots total.",f"{result['native_slots']} gated native slots total.")
        text += " Use ./pm pool to inspect capacity."
        if policy=="choice":
            text += (" Use submit --auto for context routing. The supervisor now owns Probe lifecycle."
                     " Disregard previous manual service instructions. Use ./pm probe directly and"
                     " ./pm probe --rotate to request idle rotation. Never start or stop services yourself.")
            text += " For stable providers use ./pm checkpoint ID... --expected-reuse N (forecast checks, default minimum 3)."
        if arm == 'proofmason' and 'fork_turns="none"' not in text:
            current = (code/'task/PROMPT.md').read_text()
            text += '\n' + current[current.index('For every NEW peer'):current.index('Do not fill the limit')]
        if arm == 'proofmason' and 'board_exchange' not in text:
            rules = (code/'task/PROMPT.md').read_text()
            text += '\n' + rules[rules.index('For every helper evaluated'):rules.index('The main agent also proves')]
        prompt.write_text(text+'\n')
        (dst/'task/CONTINUE.txt').write_text(
            'Resume this campaign. Read /task/PROMPT.md and /log/status.json for remaining_seconds. '
            'Previous processes and caches are gone. Check service and worker liveness before restarting them. '
            'Resume the original peer threads and relay the updated rules. Keep proofs, receipts and board. '
            'Continue accepting until all contracts pass, then end the agent turn for supervisor validation.\n')
    subprocess.run(['docker','run','--rm','--network','none','--read-only','--memory','512m',
                    '-v',str(old/'metrics')+':/previous:ro','-v',str(log)+':/new',
                    prior['Image'],'cp','-a','/previous','/new/metrics'],check=True)
    check(sha(log/'metrics/events.jsonl')==sha(old/'metrics/events.jsonl'),'Ledger changed')
    with (dst/'work/state/timeline.jsonl').open('a') as out:
        print(json.dumps(dict(event_type='container_restarted',campaign_id=run,event_id=uuid.uuid4().hex,
            schema_version=2,utc_ns=time.time_ns(),monotonic_ns=time.monotonic_ns(),previous_container=prior['Id'],
            producer='restore',producer_seq=1,agent_id='supervisor')),file=out)
    checkpoint = dict(run_id=run,thread_id=thread,consumed_seconds=consumed,container=dst.name,
        original_started_at=result.get('original_started_at',result['started_at']),invocations=result['invocations'],
        selected_sha256=sha(state/'selected.json'),board_sha256=None if basic else sha(state/'board.json'),
        benchmark_sha256=sha(dst/'task/benchmark.json'),verified_targets=verified,
        previous_archive_sha256=sha(old/'archive.json'),previous_container=prior['Id'],sessions=len(sessions),
        agent_threads=result.get("agent_threads",3),
        native_slots=result["native_slots"],heap_policy=heap_policy,arm=arm,checker_policy=policy,budget_seconds=budget,tools=files)
    checkpoint['recovery_charged_seconds'] = result.get('recovery_charged_seconds',0)
    if recovery:
        checkpoint.update(recovery=recovery,heap_transfers=transfers)
    checkpoint['segments'] = result.get('segments',[])
    if not checkpoint['segments'] and result.get('consumed_seconds'):
        checkpoint['segments'].append([result['original_started_at'],0])
    if not checkpoint['segments'] or checkpoint['segments'][-1][0]!=result['started_at']:
        checkpoint['segments'].append([result['started_at'],result.get('consumed_seconds',0)])
    if exact:
        checkpoint['restore_mode'] = 'exact'
        # Legacy exact runs still execute their original harness and policy checks.
        checkpoint['scheduling'] = {k:manifest['config'][k] for k in
            ('scheduler','probe_policy','step_cache','heap_strategy','quota_drain_seconds','ablations','command_timeout_s',
             'recovery_heap','periodic_build','negative_fact_cache','final_validation_seconds',
             'retirement_policy','knowledge_demand','repository_ranking')
            if k in manifest['config']}
    if result['status']=='quota_exhausted':
        checkpoint['phase'] = 'resumable'
    (log/'resume.json').write_text(json.dumps(checkpoint,indent=2))
    return verified,len(sessions),budget-consumed


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('source',type=Path)
    ap.add_argument('destination',type=Path)
    ap.add_argument('--arm',choices=['proofmason','codex'],required=True)
    ap.add_argument('--budget',type=int,default=None)
    ap.add_argument('--policy',choices=['choice','fixed-cold'],default='choice')
    ap.add_argument('--exact', action='store_true', help='Keep original code, prompts and cumulative budget')
    args = ap.parse_args()
    if args.budget is None:
        args.budget = read(args.source/'log/result.json')['budget_seconds'] if args.exact else 43200
    print('verified targets, sessions, remaining seconds',
          stage(args.source.resolve(),args.destination.resolve(),args.arm,args.budget,args.policy,exact=args.exact))
