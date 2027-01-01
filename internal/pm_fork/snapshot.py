"""Snapshot only finalized, isolated v5 campaigns. No model is called by this module."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import uuid

from regen.v5 import restore
from regen.v5.tooling.vero.isabelle import campaign_log as audit
from regen.v5.tooling.vero.isabelle.telemetry import EventLog, _encoded
from . import semantic, recorded
from .store import digest, encode, entries, materialize, put, read, require, store


# Original event files can be root-only. Verify their bytes against the projection
# inside an isolated reader before storing just one reversible representation.
CHECK_LEDGER = """
import hashlib, json, pathlib, sys
p = pathlib.Path('/metrics')
def check(x):
    if not x: raise ValueError('Mismatched immutable ledger')
m = json.loads((p/'manifest.json').read_bytes())
check(m == dict(run_id=sys.argv[1], schema_version=1))
seen = set()
with (p/'events.jsonl').open('rb') as stream:
    for line in stream:
        e = json.loads(line)
        key = hashlib.sha256(e['event_id'].encode()).hexdigest() + '.json'
        check(key not in seen and e['run_id']==m['run_id'] and e['schema_version']==1)
        seen.add(key)
        raw = (json.dumps(e,sort_keys=True,ensure_ascii=False,allow_nan=False)+'\\n').encode()
        check((p/'events'/key).read_bytes()==raw)
check(seen == {x.name for x in (p/'events').glob('*.json')})
print(hashlib.sha256((p/'events.jsonl').read_bytes()).hexdigest())
"""


def inspect(name):
    require(re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]*', name), 'Invalid container name')
    prior, = json.loads(subprocess.check_output(['docker','inspect','--type=container',name]))
    require(prior['State']['Status'] == 'exited', 'Need a stopped, finalized v5 campaign')
    return prior


def tree(path, name, skip=()):
    """Never follow links outside the campaign or snapshot a user login."""
    require(path.resolve() == path and path.is_dir(), f'Unsafe root: {name}')
    yield name, path
    for p in sorted(path.iterdir()):
        if p.name in skip or p.name == '__pycache__':
            continue
        rel = name + '/' + p.name
        if p.is_symlink():
            # Only the relative built link and archived heap objects are persistent.
            target = os.readlink(p)
            if re.fullmatch(r'work/state/refine/services/[0-9a-f]{32}/home/\.isabelle/heaps/[^/]+/PM_Warm',rel):
                # Ephemeral absolute link inside the stopped container. The real
                # object is stored with the checkpoint, the launcher remaps it.
                continue
            require(not Path(target).is_absolute() and
                    ((rel=='work/state/refine/built' and re.fullmatch(r'runs/[0-9a-f]{32}/repo',target)) or
                     (rel.startswith('work/state/refine/runs/') and p.name=='PM_Warm' and
                      p.resolve().parent == p.parents[7]/'log/heap-objects' and
                      re.fullmatch('[0-9a-f]{64}',p.resolve().name))),
                    f'Nonportable link: {rel}')
        if p.is_symlink() or not p.is_dir():
            yield rel, p
        else:
            yield from tree(p, rel, skip)


def source_paths(root, home):
    for folder in ('work', 'task', 'tooling'):
        yield from tree(root/folder, folder)
    # Use only this campaign's dedicated home. Exclude authentication,
    # machine configuration, sockets, caches and abandoned writer locks.
    codex = home/'.codex'
    for name in ('sessions','archived_sessions'):
        if (codex/name).exists():
            yield from tree(codex/name, 'agent-home/.codex/'+name)
    for p in sorted(codex.iterdir()):
        if re.fullmatch(r'(?:goals|memories|queue|state|thread_history|turn_metadata)_\d+\.sqlite(?:-wal)?',p.name):
            require(not p.is_symlink(), 'Linked session database')
            yield 'agent-home/.codex/'+p.name, p
    for p in sorted((root/'log').iterdir()):
        if p.name in ('cutoff','heap-objects'):
            yield from tree(p, 'log/'+p.name)
        elif p.is_file() and p.suffix in ('.json','.log','.jsonl'):
            require(not p.is_symlink(), 'Linked log')
            yield 'log/'+p.name, p
    yield 'log/metrics/events.jsonl',root/'log/metrics/events.jsonl'


def sessions(root, home, run, n):
    log = root/'log'
    thread = next((e['thread_id'] for e in audit.lines(log/'events-0001.jsonl')
                   if e.get('type')=='thread.started'), None)
    require(thread, 'Missing main thread')
    ids = {thread}
    events = set()
    for e in audit.lines(log/'metrics/events.jsonl'):
        events.add(e['event_id'])
        if e['kind'] == 'invocation_thread':
            ids.add(e['thread_id'])
    require(f'end:{run}:{n:04d}' in events and f'start:{run}:{n+1:04d}' not in events,
            'Invocation boundary missing')
    paths = list((home/'.codex/sessions').rglob('*.jsonl'))
    require(all(any(p.stem.endswith(i) for p in paths) for i in ids), 'Missing session history')
    transcripts = paths + list((home/'.codex/archived_sessions').rglob('*.jsonl'))
    require(all(any(p.stem.endswith(i) for i in ids) for p in transcripts),
            'Unbound session in the dedicated home')
    return thread, len(paths)


def capture(root: Path, vault: Path):
    root, vault = root.resolve(),vault.resolve()
    log = root/'log'
    result = restore.read(log/'result.json')
    run = result['run_id']
    prev = restore.read(log/'resume.json') if (log/'resume.json').is_file() else {}
    prior = inspect(prev.get('container', run))
    mounts = {m['Destination']:Path(m['Source']) for m in prior['Mounts']}
    home = mounts['/agent-home']
    env = dict(x.split('=',1) for x in prior['Config']['Env'] if '=' in x)
    manifest = restore.read(log/'environment-manifest.json')
    require(all(mounts[k] == root/k.lstrip('/') for k in ('/work','/task','/log')) and
            mounts['/internal/tooling']==root/'tooling' and env['CAMPAIGN_ID']==run and
            prior['Image']==manifest['image_digest'], 'Source mounts or identity mismatch')
    require(home.resolve()==home and home!=Path.home() and (home/'.codex').resolve()==home/'.codex'
            and not vault.is_relative_to(home) and not vault.is_relative_to(root), 'Unsafe home or vault')
    require(result['status'] in {'paused','interrupted','budget_exhausted','storage_pressure',
                                 'quota_exhausted','recovery_exhausted','resource_drift',
                                 'full_submission_ready_for_audit'}, 'Incomplete source')
    require(not audit.verify_archive(log), 'Archive verification failed')
    require((log/'metrics/events.jsonl').resolve()==log/'metrics/events.jsonl', 'Unsafe ledger')
    archive = audit.sha(log/'archive.json')
    restore.exact_files(root,manifest)
    verified = restore.verify(root,root,run)
    require(verified==result['selected_targets'], 'Wrong selection count')
    if result['status']=='quota_exhausted':
        require(audit.checkpoint_files(root/'work/state/refine',home/'.codex') ==
                restore.read(log/'quota-checkpoint.json')['files'], 'Quota checkpoint mismatch')
    ledger = subprocess.check_output(['docker','run','--rm','--pull=never','--network=none',
        '--read-only','--cap-drop=ALL','--memory=512m','--entrypoint=python3',
        '-v',f'{log}/metrics:/metrics:ro',prior['Image'],'-I','-B','-c',CHECK_LEDGER,run],
        text=True).strip()
    thread, count = sessions(root,home,run,result['invocations'])
    elapsed = result.get('consumed_total_seconds',result['budget_seconds']-result['remaining_seconds'])
    state = root/'work/state/refine'
    pending = sorted(p.stem for p in (state/'jobs').glob('*.json')
                     if restore.read(p)['state'] in ('queued','running'))
    require(elapsed == result['budget_seconds']-result['remaining_seconds'] and elapsed > 0,
            'Invalid cumulative budget')
    if (log/'pending.json').exists():
        require(pending==sorted(restore.read(log/'pending.json')['jobs']), 'Queue differs from supervisor')
    info = dict(run=run, active_seconds=elapsed, finished_at=result['finished_at'],
                original_started_at=result.get('original_started_at',result['started_at']),
                container=prior['Id'], image=prior['Image'], arm=env['PM_ARM'],
                status=result['status'], parent=prev.get('internal_snapshot'),
                thread=thread, sessions=count, pending=pending, archive=archive, ledger=ledger,
                semantic=semantic.capture(root), integrity=restore.read(log/'integrity.json'))
    with store(vault,write=True) as db:
        report = put(db,source_paths(root,home),info)
        end = inspect(prior['Id'])
        require(prior['State']['FinishedAt']==end['State']['FinishedAt'] and
                audit.sha(log/'archive.json')==archive and audit.sha(log/'metrics/events.jsonl')==ledger,
                'Changed campaign or ledger while recording')
    return dict(**report, **summary(info))


def summary(info):
    sem = info['semantic']
    return dict(run=info['run'],active_seconds=info['active_seconds'],finished_at=info['finished_at'],
                parent=info['parent'],status=info['status'],selected=sem['selected'],
                sessions=info['sessions'],pending=len(info['pending']),resident_records=len(sem['residents']),
                prefixes={k:v['count'] for k,v in sem['probes'].items()},heaps=len(sem['heaps']),
                warnings=sem['warnings'],unknown_tail=info['integrity'].get('unknown_tail'))


def lookup(db, run, at, *, previous=False, tip=None):
    """Never choose between sibling branches or silently round a timestamp."""
    family = {k:v for k,v in entries(db) if v['run']==run}
    if tip:
        chain = {}
        while tip and tip in family:
            chain[tip] = family.pop(tip)
            tip = chain[tip]['parent']
        family = chain
    if isinstance(at, datetime):
        require(at.tzinfo is not None, 'Use an ISO timestamp with a time zone')
        times = [(datetime.fromisoformat(i['finished_at']),k) for k,i in family.items()]
    else:
        times = [(i['active_seconds'],k) for k,i in family.items()]
    candidates = [(t,k) for t,k in times if t<=at]
    require(candidates, 'No checkpoint at or before this time')
    when = max(candidates)[0]
    require(previous or when==at, f'No exact checkpoint. Nearest earlier checkpoint is {when}. Use --previous explicitly')
    keys = [k for t,k in candidates if t==when]
    parents = {m['parent'] for m in family.values()}
    require(len(keys)==1 and len(family.keys() - parents)==1, 'Ambiguous lineage. Supply --tip or an exact snapshot ID')
    return keys[0]


def rebuild_ledger(root, info):
    path = root/'log/metrics'
    require(audit.sha(path/'events.jsonl')==info['ledger'],'Changed ledger')
    log = EventLog(path, {'schema_version':1,'run_id':info['run']})
    for row in audit.lines(path/'events.jsonl'):
        with log._path(row['event_id']).open('xb') as f:
            f.write(_encoded(row))


def scheduling(config, engine):
    keys = ('scheduler','probe_policy','step_cache','heap_strategy','quota_drain_seconds','ablations',
            'command_timeout_s','recovery_heap','retirement_policy',
            'periodic_build','negative_fact_cache','final_validation_seconds')
    if engine == 'frozen':
        keys += ('knowledge_demand','repository_ranking')
    return {k:config[k] for k in keys if k in config}


def engine_files(stage, manifest, engine):
    """Overlay only the production allowlist. Never copy regen/v5/work/state."""
    frozen = restore.exact_files(stage, manifest)
    files = dict(frozen)
    if 'task/verification-only' in frozen:
        require(engine == 'frozen', 'Basic runs require the frozen verification tools')
    if engine == 'current':
        from regen.v5.__main__ import prepare
        with tempfile.TemporaryDirectory() as scratch:
            src = Path(scratch)/'prepared'
            prepare(stage/'task/benchmark.json',src)
            # Keep custom task instructions. Migrate just the incompatible CLI
            # advice in old ProofMason prompts. Never change the frozen arm.
            for rel in ('task/PROMPT.md','task/CONTINUE.txt'):
                path = stage/rel
                text = restore.upgrade_lookup_prompt(path.read_text())
                if rel.endswith('CONTINUE.txt'):
                    text = ''.join(line for line in text.splitlines(keepends=True)
                                   if not line.startswith('For unresolved proof goals, ./pm find --from-probe '))
                if manifest['config'].get('checker_policy') == 'choice' and (
                        'probe-server' in text or 'touch state/probe' in text):
                    text += ('\nUpdated service policy supersedes manual server instructions. '
                             'Use ./pm probe directly. Never start or stop checker services.\n')
                if text != path.read_text():
                    require(path.resolve()==path, 'Linked prompt path')
                    path.write_text(text)
                    files[rel] = audit.sha(path)
            for rel in ('work/knowledge_demand.py','work/knowledge_graph.py'):
                if rel in files:
                    # Only the private materialization, never the snapshot.
                    retired = stage/'retired-tools'/Path(rel).name
                    retired.parent.mkdir(exist_ok=True)
                    require(retired.resolve()==retired and not retired.exists(), 'Unsafe retired tool')
                    (stage/rel).rename(retired)
                    del files[rel]
            for rel, key in restore.read(src/'manifest.json').items():
                if rel in ('task/benchmark.json','task/PROMPT.md','task/CONTINUE.txt'):
                    continue
                target = stage/rel
                require(target.resolve()==target, 'Linked engine path')
                target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(src/rel,target)
                files[rel] = key
    else:
        require(engine=='frozen','Unknown engine')
    return files, sorted(k for k in files.keys() | frozen.keys() if files.get(k)!=frozen.get(k))


def stage_checkpoint(stage, dst, key, info, engine, duration, context, hot=None, hot_cache=None, planning=False, controlled=False):
    log = stage/'log'
    state = stage/'work/state/refine'
    manifest = restore.read(log/'environment-manifest.json')
    config = manifest['config']
    result = restore.read(log/'result.json')
    run = info['run']
    require(result['status']!='full_submission_ready_for_audit','Already complete. Use offline projection')
    used = info['active_seconds']
    budget = result['budget_seconds'] if duration is None else used+duration
    require(0 < used < budget,'No active time left. Set an explicit positive --duration for a development extension')
    require(audit.sha(log/'archive.json')==info['archive'] and not audit.verify_archive(log),'Changed archive')
    verified = restore.verify(stage, stage, run)
    semantic.verify(stage,info['semantic'])
    require(not any(lane['missing'] for lane in info['semantic']['probes'].values()),'Missing Probe prefix')
    rebuild_ledger(stage,info)
    thread, count = sessions(stage,stage/'agent-home',run,result['invocations'])
    require((thread,count)==(info['thread'],info['sessions']),'Changed session history')
    files, changed = engine_files(stage,manifest,engine)
    # Archived logs cannot masquerade as fresh observations in the new supervisor.
    recovery = restore.read(log/'recovery-index.json') if 'recovery-index.json' in restore.read(log/'archive.json') else {}
    archive = stage/'parent-log'
    archive.mkdir()
    for path in log.iterdir():
        if path.name not in ('metrics','heap-objects') and not re.fullmatch(
                r'(events-\d+\.jsonl|stderr-\d+\.log|usage-\d+\.json)',path.name):
            path.rename(archive/path.name)
    n = result['invocations']
    restore.retire_checkers(state.parent,n)
    with (state.parent/'timeline.jsonl').open('a') as out:
        print(json.dumps(dict(event_type='container_restarted',campaign_id=run,event_id=uuid.uuid4().hex,
              schema_version=2,utc_ns=time.time_ns(),monotonic_ns=time.monotonic_ns(),
              previous_container=info['container'],producer='restore',producer_seq=1,agent_id='supervisor')),file=out)
    segments = list(result.get('segments') or [[info['original_started_at'],0]])
    if segments[-1][0]!=result['started_at']:
        segments.append([result['started_at'],result.get('consumed_seconds',0)])
    cp = dict(run_id=run,thread_id=thread,consumed_seconds=used,container=dst.name,
              original_started_at=info['original_started_at'],invocations=n,
              selected_sha256=audit.sha(state/'selected.json'),
              board_sha256=None if (stage/'task/verification-only').is_file() else audit.sha(state/'board.json'),
              benchmark_sha256=audit.sha(stage/'task/benchmark.json'),verified_targets=verified,
              previous_archive_sha256=info['archive'],previous_container=info['container'],sessions=count,
              agent_threads=result['agent_threads'],native_slots=result['native_slots'],
              heap_policy=config.get('heap_policy',audit.DEFAULT_HEAP_POLICY),arm=info['arm'],
              checker_policy=config['checker_policy'],budget_seconds=budget,tools=files,
              recovery_charged_seconds=result.get('recovery_charged_seconds',0),segments=segments,
              recovery=recovery,scheduling=scheduling(config,engine),image_digest=info['image'],
              internal_snapshot=key,internal_engine=engine,internal_changes=changed,
              internal_state=digest(encode(audit.checkpoint_files(state,stage/'agent-home/.codex'))))
    if controlled:
        from .planning import check_slots
        check_slots(cp)
        require(engine=='current' and cp['checker_policy']=='choice', 'Controlled routing requires current choice engine')
        cp['internal_route'] = 'auto-v4'
        cp['internal_queue_workers'] = cp['native_slots']
        prompt = stage/'task/CONTINUE.txt'
        require(not prompt.is_symlink() and audit.sha(prompt)==files['task/CONTINUE.txt'], 'Unexpected prompt')
        with prompt.open('a') as stream:
            stream.write('\nAll new formal submissions use automatic routing, regardless of route flags. Use ./pm submit --auto.\n'
                         'The supervisor starts and monitors all ./pm worker processes. Do not start or stop queue workers. This supersedes earlier worker launch instructions.\n')
        files['task/CONTINUE.txt'] = audit.sha(prompt)
        if 'task/CONTINUE.txt' not in changed:
            changed.append('task/CONTINUE.txt')
    if planning:
        from .planning import install as install_plan
        install_plan(stage, cp)
    require(context in ('full','recorded'), 'Unknown warm-up scope')
    if context=='recorded':
        require(config['checker_policy']=='choice','Recorded mode needs choice policy')
        cp['internal_resident'] = recorded.install(stage, files, changed, info['semantic'],
                                                   restore.read(state/'selected.json'))
    cache_status = 'explicit'
    if hot_cache is not None:
        require(hot is None, 'Select one hot pack source')
        from .hot import cached
        (log/'resume.json').write_text(json.dumps(cp,indent=2))
        hot, cache_status = cached(stage, cp, hot_cache)
    if hot is not None:
        from .hot import install
        install(stage, cp, hot)
    (stage/'home-location').write_text(str(dst/'agent-home'))
    (stage/'semantic.json').write_bytes(encode(info['semantic']))
    (log/'resume.json').write_text(json.dumps(cp,indent=2))
    report = summary(info)
    if planning:
        report['planning'] = cp['internal_planning']
    if context=='recorded':
        report['resident_goal_count'] = len(cp['internal_resident']['ids'])
        report['warnings'] = [w.replace('all selected targets', 'recorded Resident targets')
                              for w in report['warnings']]
    if hot is not None:
        report['hot_pack'] = cp['internal_hot']['pack']
        report['hot_cache'] = cache_status
        report['warnings'] = [w for w in report['warnings'] if not w.startswith('No matching Resident heap')]
    return dict(snapshot=key,branch=dst.name,engine=engine,changed=changed,context=context,
                remaining_seconds=budget-used,**report)


def fork(vault: Path, key: str, dst: Path, *, engine='frozen', duration=None, context='full', hot=None, hot_cache=None, planning=False, controlled=False):
    """Publish only a complete branch. Only --hot-cache misses need Docker."""
    dst = dst.absolute()
    require(dst.resolve()==dst and not dst.exists() and not dst.is_relative_to(vault.resolve())
            and re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_.-]+',dst.name), 'Use a new private branch directory')
    dst.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dst.parent) as tmp:
        stage = Path(tmp)/'stage'
        stage.mkdir(mode=0o700)
        with store(vault) as db:
            snapshot = read(db,key)
            materialize(db,snapshot,stage)
        report = stage_checkpoint(stage,dst,key,snapshot['metadata'],engine,duration,context,hot,hot_cache,planning,controlled)
        require(not dst.exists(), 'Branch already exists')
        stage.rename(dst)
    return report
