"""Stage a new continuation from a stopped v5 container. Never start the model here."""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid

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
    check(not audit_timeline(events, selected, run, read(source/'log/result.json')['native_slots'])['issues'], 'Invalid selection timeline')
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
        for name in ('generation', 'generation.tmp', 'request', 'stop', 'server.log', 'prefixes.json'):
            path = lane/name
            if path.exists() or path.is_symlink():
                path.rename(lane/f'{name}.previous.{invocation}')
    for path in state.glob('service*.json'):
        if re.fullmatch(r'service(?:-[1-9][0-9]*)?\.json', path.name):
            path.rename(state/f'{path.stem}.previous.{invocation}.json')


def stage(src, dst, arm, budget, policy):
    old = src/'log'
    result = read(old/'result.json')
    run = result['run_id']
    consumed = result.get('consumed_total_seconds',result['budget_seconds']-result['remaining_seconds'])
    check(result['status'] in {'budget_exhausted','interrupted','paused','storage_pressure',
                               'recovery_exhausted','resource_drift'}, 'Not a stopped checkpoint')
    check(0 < consumed < budget and not verify_archive(old), 'Archive or budget invalid')
    name = read(src/'log/resume.json').get('container',run) if (old/'resume.json').exists() else run
    prior = json.loads(subprocess.check_output(['docker','inspect',name]))[0]
    mounts = {x['Destination']:Path(x['Source']) for x in prior['Mounts']}
    check(prior['State']['Status']=='exited' and mounts['/work']==src/'work' and
          mounts['/log']==old and prior['Image']==read(old/'environment-manifest.json')['image_digest'],
          'Container identity mismatch')
    check(not dst.exists() and not dst.is_relative_to(src), 'Use a separate new output directory')
    dst.mkdir(mode=0o700)
    for key in ('task','work','tooling'):
        shutil.copytree(src/key,dst/key,symlinks=True,ignore=shutil.ignore_patterns('__pycache__'))
    log = dst/'log'
    log.mkdir()
    home = dst/'agent-home'
    shutil.copytree(mounts['/agent-home']/'.codex',home/'.codex',symlinks=True,
                    ignore=shutil.ignore_patterns('auth.json','tmp','thread-writer-locks'))
    (dst/'home-location').write_text(str(home))
    for pattern in ('events-*.jsonl','stderr-*.log','usage-*.json'):
        for f in old.glob(pattern):
            shutil.copyfile(f,log/f.name)
    verified = verify(dst,src,run)
    state = dst/'work/state/refine'
    retire_checkers(state.parent, result['invocations'])
    thread = next(e['thread_id'] for e in lines(log/'events-0001.jsonl') if e.get('type')=='thread.started')
    sessions = list((home/'.codex/sessions').rglob('*.jsonl'))
    check(any(thread in p.name for p in sessions), 'Original session missing')
    manifest = read(old/'environment-manifest.json')
    check(result.get("agent_threads",3) == manifest["config"].get("agent_threads",3), "Agent limit mismatch")
    original = manifest['files']
    heap_policy = manifest['config'].get('heap_policy', DEFAULT_HEAP_POLICY)
    check(result.get('heap_policy', heap_policy) == heap_policy, 'Heap policy mismatch')
    for k in ('/task/benchmark.json','/task/initial-plan.json'):
        if k in original:
            check(sha(dst/k[1:]) == original[k], 'Changed fixed input')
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
    prompt = dst/'task/PROMPT.md'
    text = prompt.read_text().replace('7200-second cutoff',f'{budget}-second cumulative active cutoff')
    text = text.replace(text.splitlines()[1], 'Keep the existing plan and ownership. Resume the existing agents within the configured limit. Do not run plan again.')
    text += '\nNever create new harnesses, schedulers, cache layers or proof automation. Use the supplied CLI only. '
    text += 'Stop idle services before large checks or the final build. '
    if arm=='proofmason':
        text += 'Use ./pm advise on recovery or queue pressure. Record decisions with ./pm note. '
    if policy=='fixed-cold':
        text += 'Use cold formal checks only. Never start serve or request --resident. '
    text = text.replace("Four gated native slots total.",f"{result['native_slots']} gated native slots total.")
    text += " Use ./pm pool before allocating services. With one slot stop Probe before cold checks."
    if policy=="choice":
        text += " Use submit --auto for context routing. Extra instances use serve --lane N and probe-server --lane N."
        text += " For stable providers use ./pm checkpoint ID... --expected-reuse N (forecast checks, default minimum 3)."
    prompt.write_text(text+'\n')
    (dst/'task/CONTINUE.txt').write_text(
        'Resume this campaign. Read /task/PROMPT.md and /log/status.json for remaining_seconds. '
        'Previous processes and caches are gone. Check service and worker liveness before restarting them. '
        'Resume the original peer threads and relay the updated rules. Keep proofs, receipts and board. '
        'Continue accepting until all contracts pass, then run ./pm build.\n')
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
        selected_sha256=sha(state/'selected.json'),board_sha256=sha(state/'board.json'),
        benchmark_sha256=sha(dst/'task/benchmark.json'),verified_targets=verified,
        previous_archive_sha256=sha(old/'archive.json'),previous_container=prior['Id'],sessions=len(sessions),
        agent_threads=result.get("agent_threads",3),
        native_slots=result["native_slots"],heap_policy=heap_policy,arm=arm,checker_policy=policy,budget_seconds=budget,tools=files)
    (log/'resume.json').write_text(json.dumps(checkpoint,indent=2))
    return verified,len(sessions),budget-consumed


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('source',type=Path)
    ap.add_argument('destination',type=Path)
    ap.add_argument('--arm',choices=['proofmason','codex'],required=True)
    ap.add_argument('--budget',type=int,default=43200)
    ap.add_argument('--policy',choices=['choice','fixed-cold'],default='choice')
    args = ap.parse_args()
    print('verified targets, sessions, remaining seconds',
          stage(args.source.resolve(),args.destination.resolve(),args.arm,args.budget,args.policy))
