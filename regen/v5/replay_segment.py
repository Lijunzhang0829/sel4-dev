"""Offline v5 segment replay, with a growing selection and unmodified native receipts."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import time
import threading
from datetime import datetime

HERE = Path(__file__).resolve().parent


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    path.write_text(json.dumps(data, indent=2))


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def prepare(root, dest):
    from .restore import verify_archive, sha
    log = root/'log'
    require(not verify_archive(log), 'Archive mismatch')
    cp = read(log/'resume.json')
    start = datetime.fromisoformat(read(log/'start.json')['started_at']).timestamp()
    state = root/'work/state/refine'
    initial = root.parent/cp['run_id']/'log/cutoff/selected.json'
    require(sha(initial)==cp['selected_sha256'], 'Original selection mismatch')
    require(sha(root/'task/benchmark.json')==cp['benchmark_sha256'], 'Benchmark mismatch')
    dest.mkdir(parents=True,mode=0o700)
    shutil.copyfile(initial,dest/'selected.json')
    shutil.copyfile(root/'task/benchmark.json',dest/'benchmark.json')
    from .work import native
    previous = initial.parents[2]
    board = previous/'work/state/refine/board.json'
    require(sha(board)==cp['board_sha256'],'Original board mismatch')
    shutil.copyfile(board,dest/'board.json')
    pending = read(previous/'log/pending.json')['jobs']
    save(dest/'pending.json',{key:read(previous/'work/state/refine/jobs'/(key+'.json')) for key in pending})
    # Check the archived sequence without giving this simulated selection to Isabelle.
    inv = native.Inventory.__new__(native.Inventory)
    inv.scope = 'refine'
    inv.spec = read(dest/'benchmark.json')
    inv.by_id = {c['id']:c for c in inv.spec['contracts']}
    selected = read(initial)
    prior = stamp = None
    begins = {}
    steps = []
    for line in (log/'timeline.jsonl').read_bytes().splitlines():
        e = json.loads(line)
        at = e['utc_ns']/1e9
        key = e.get('native_run_id')
        if e['event_type']=='build_published' and at<start:
            prior = key
            stamp = at-datetime.fromisoformat(cp['original_started_at']).timestamp()
        if at<start:
            continue
        if e['event_type']=='native_started':
            begins[key]=at-start
        if e['event_type']!='native_finished' or e['status']=='error':
            continue
        folder = state/'runs'/key
        r = read(folder/'result.json')
        require(r['run']==key and r['status']==e['status'] and r['operation']==e['operation']
                and r['target_ids']==e['target_ids'], 'Invalid receipt')
        step = dict(run=key,op=e['operation'],status=r['status'],sha=r['source_sha256'],
                    roots=e['target_ids'],verified=r.get('verified'),at=begins[key],
                    original_s=r['seconds'],original_loads=len(r.get('loaded') or []))
        if e['operation']=='check-batch':
            job = read(state/'jobs'/(e['job_id']+'.json'))
            proposal = read(folder/'submission.json')
            require(proposal==job['inputs'], 'Archived submission mismatch')
            providers = set(r['ids'])-proposal.keys()
            if r['status']=='partial':
                require(native.verified_subset(folder,r,read(folder/'manifest.json')['inputs'])==e['verified']
                        and r['subset_sha256']==e['subset_sha256'],'Invalid partial receipt')
            if step['roots']==['c0059']:
                original = read(initial)
                require(len(providers)==94 and all(selected[k]==original[k] for k in providers)
                        and set(r['loaded'])==set(r['ids']),'Historical c0059 mismatch')
            step.update(timeout=job['timeout'],partial=r['allow_partial'],job=e['job_id'],
                        original_generation=Path(r['service']).name,subset=r.get('subset_sha256'),
                        original_reloaded=len(set(r.get('loaded') or [])-proposal.keys()),
                        submitted=max(0,job['submitted']-start))
            save(dest/(key+'.json'),proposal)
        else:
            require(e['operation']=='build','Unexpected operation')
            proposal = {}
            step.update(periodic='--periodic' in r['argv'], submitted=begins[key])
        files,order = inv.sources({**selected,**proposal},step['roots'])
        require(order==r['ids'] and native.digest(native.encode(native.file_hashes(files)))==step['sha'],
                'Archived closure mismatch: '+key)
        for k in (proposal if r['status']=='passed' else r.get('verified') or []):
            selected[k] = proposal[k]
        step['expected_selection'] = native.tr.fingerprint(selected)
        steps.append(step)
    require(prior and selected==read(log/'cutoff/selected.json'),'Incomplete segment')
    for name in ('repo','manifest.json','result.json'):
        source = state/'runs'/prior/name
        if source.is_dir():
            shutil.copytree(source,dest/name)
        else:
            shutil.copyfile(source,dest/name)
    receipt = read(dest/'result.json')
    require(receipt['status']=='passed' and receipt['operation']=='build' and
            read(dest/'manifest.json')['inputs'].items()<=read(initial).items(), 'Invalid previous build')
    for name,digest in read(dest/'manifest.json')['files'].items():
        require(sha(dest/'repo'/name)==digest, 'Previous build changed')
    save(dest/'plan.json',dict(steps=steps, prior=prior, published=stamp, consumed=cp['consumed_seconds'],
                              budget=cp['budget_seconds'], initial=cp['verified_targets']))


def inside():
    sys.path.insert(0,'/work')
    import native, schedule, routing, health
    src, out = Path('/inputs'), Path('/output')
    plan = read(src/'plan.json')
    require(not Path('/work/state').exists(),'Unexpected existing state')
    inv = native.Inventory()
    home = inv.home
    selection = read(src/'selected.json')
    require(len(selection)==plan['initial'], 'Bad starting coverage')
    native.atomic(inv.index,selection)
    shutil.copyfile(src/'board.json',home/'board.json')
    (home/'jobs').mkdir(exist_ok=True)
    for key,job in read(src/'pending.json').items():
        native.atomic(home/'jobs'/(key+'.json'),job)
    folder = inv.runs/plan['prior']
    folder.mkdir()
    for name in ('manifest.json','result.json'):
        shutil.copyfile(src/name,folder/name)
    shutil.copytree(src/'repo',folder/'repo')
    inv.built.symlink_to((folder/'repo').relative_to(home))
    os.utime(inv.built,(time.time()-plan['consumed']+plan['published'],)*2,follow_symlinks=False)
    save(home/'published-clock.json',dict(run=folder.name,active_elapsed=plan['published']))
    report = []
    step = None
    origin = time.monotonic()
    def record(**row):
        current = inv.selected()
        row.update(selected=len(current),wall_elapsed=time.monotonic()-origin,mode=os.environ['REPLAY_MODE'],scheduler=os.environ['PM_SCHEDULER'])
        if step:
            require(native.tr.fingerprint(current)==step['expected_selection'],'Selection divergence')
            row.update(original_run=step['run'],original_s=step['original_s'],
                       queue_s=dispatch-released[step['run']], original_queue_s=step['at']-step['submitted'])
        shutil.copyfile(home.parent/'timeline.jsonl',out/'timeline.jsonl')
        for result in inv.runs.glob('*/result.json'):
            evidence = out/'receipts'/result.parent.name
            if not evidence.exists():
                evidence.mkdir(parents=True)
                for path in [result,result.parent/'manifest.json',*result.parent.glob('verified-*')]:
                    if path.is_file():
                        shutil.copyfile(path,evidence/path.name)
        row['memory_peak']=int(Path('/sys/fs/cgroup/memory.peak').read_text())
        report.append(row)
        save(out/'results.json',report)
        print(row,flush=True)
    def serve():
        child = sp.Popen(['./pm','serve'],stdout=sp.DEVNULL)
        end = time.monotonic()+360
        while not list(routing.residents(home)):
            require(child.poll() is None and time.monotonic()<end,'Resident startup failure')
            time.sleep(.2)
        return child,Path(read(home/'service.json')['path'])
    def check_batch(file,timeout,partial=False):
        cmd=['./pm','check-batch',str(file),'--resident','--timeout',str(timeout)]
        result=sp.run(cmd+(['--partial'] if partial else []),capture_output=True,text=True)
        if not result.stdout.strip():
            raise RuntimeError(result.stderr[-500:])
        return read(inv.runs/result.stdout.split()[0]/'result.json')
    child,service=serve()
    warm=check_batch(inv.index,9000)
    require(warm['status']=='passed' and set(warm['loaded'])==selection.keys(),'Reconstruction failed')
    versions=read(service/'cost.json')['versions']
    require(versions==routing.versions(inv.sources(selection,sorted(selection))[1],selection),
            'Version mismatch')
    save(home/'reconstruction-clock.json',dict(verified=True,active_elapsed=plan['consumed'],
                                             resident=service.name,versions=versions))
    record(operation='warm',seconds=warm['seconds'],generation=service.name)
    baseline=not schedule.enabled()
    started=time.monotonic()
    released = {}
    historical = os.environ['REPLAY_MODE']=='historical'
    signals = {s['run']:threading.Event() for s in plan['steps']}
    def submit():
        # Arrival order can differ from the order of checker claims.
        for item in sorted(plan['steps'],key=lambda s:s['submitted']):
            time.sleep(max(0,started+item['submitted']-time.monotonic()))
            released[item['run']] = time.monotonic()
            signals[item['run']].set()
    if historical:
        threading.Thread(target=submit,daemon=True).start()
    for step in plan['steps']:
        if historical:
            signals[step['run']].wait()
        else:
            released[step['run']] = time.monotonic()
        dispatch = time.monotonic()
        # Freeze the historical decision clock even in accelerated mode.
        active=plan['consumed']+step['at']
        os.environ.update(PM_ACTIVE_ORIGIN=str(time.monotonic()-active),
                          PM_ACTIVE_UNTIL=str(time.monotonic()+plan['budget']-active))
        if step['op']=='build':
            started_build=time.monotonic()
            cmd=['./pm','build']+(['--periodic'] if step['periodic'] else [])
            proc=sp.Popen(cmd,stdout=sp.PIPE,text=True)
            while proc.poll() is None:
                if baseline and health.locked(home/'build.lock'):
                    import manager
                    manager.stop_idle(home)
                time.sleep(.2)
            text=proc.stdout.read()
            require(proc.returncode==0,'Build failed')
            deferred='Deferred partial' in text
            if not deferred:
                receipt=read(inv.built.resolve().parent/'result.json')
                require(receipt['status']=='passed' and receipt['source_sha256']==step['sha'],
                        'Build source mismatch')
            count=len(read(inv.built.resolve().parent/'manifest.json')['inputs'])
            record(operation='build',deferred=deferred,coverage=count,retained=child.poll() is None,
                   seconds=time.monotonic()-started_build)
            if step['periodic'] and not baseline:
                require(deferred and child.poll() is None and count==len(read(src/'manifest.json')['inputs'])
                        and not (service/'stop').exists(), 'OPT-01 failed')
            if not step['periodic']:
                require(not deferred and count==len(inv.by_id),'OPT-14 failed')
        else:
            if child.poll() is not None:
                child,service=serve()
            file=src/(step['run']+'.json')
            proposed=read(file)
            try:
                files,order=inv.sources({**inv.selected(),**proposed},sorted(proposed))
            except ValueError as error:
                save(out/'blocked.json',dict(run=step['run'],error=str(error)))
                raise
            if step['roots']==['c0059']:
                current = inv.selected()
                require(len(order)==95 and all(selection[k]==current[k] for k in order if k not in proposed),
                        'OPT-08 provider mismatch')
            require(native.digest(native.encode(native.file_hashes(files)))==step['sha'],
                    'Provider closure mismatch: '+step['run'])
            row=check_batch(file,step['timeout'],step['partial'])
            require(row['source_sha256']==step['sha'] and row['status']==step['status']
                    and row.get('subset_sha256')==step['subset'] and row.get('verified')==step['verified'], 'Unexpected result: '+step['run'])
            if row['status'] in ('passed','partial'):
                sp.run(['./pm','accept',row['run']]+(['--partial'] if row['status']=='partial' else []),
                       check=True,stdout=sp.DEVNULL)
            loaded=set(row.get('loaded',[]))-set(step['roots'])
            if step.get('job'):
                (home/'jobs'/(step['job']+'.json')).unlink(missing_ok=True)
            record(operation='check',roots=step['roots'],status=row['status'],reloaded=len(loaded),
                   original_reloaded=step['original_reloaded'],seconds=row['seconds'],generation=service.name,
                   sha=step['sha'],attempt=row['run'])
            if step['roots']==['c0059']:
                if baseline:
                    require(len(loaded)==94 and row['service']!=warm['service'],'Failed to reproduce eviction')
                else:
                    require(not loaded and row['service']==warm['service'],'OPT-08 failed')
        if os.environ.get('STOP_AFTER') in step['roots'] and step['op']=='check-batch':
            break
    (service/'stop').touch()
    shutil.copyfile(home.parent/'timeline.jsonl',out/'timeline.jsonl')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('run',type=Path)
    p.add_argument('dest',type=Path)
    p.add_argument('--mode',choices=['historical','asap'],default='asap')
    p.add_argument('--scheduler',choices=['baseline','adaptive'],default='adaptive')
    p.add_argument('--stop-after')
    p.add_argument('--slots',type=int,default=4)
    p.add_argument('--budget',type=int,default=18000)
    p.add_argument('--prepare-only',action='store_true')
    a=p.parse_args()
    require(a.budget>0 and a.slots>0,'Invalid replay budget or slots')
    require(not a.dest.exists() and not a.dest.resolve().is_relative_to(a.run.resolve()),'Need fresh output')
    dest=a.dest.resolve()
    dest.mkdir(parents=True,mode=0o700)
    prepare(a.run.resolve(),dest/'inputs')
    if a.prepare_only:
        return
    old,=json.loads(sp.check_output(['docker','inspect',a.run.name]))
    require(old['Image']==read(a.run/'log/environment-manifest.json')['image_digest'],'Image mismatch')
    mounts={m['Destination']:m['Source'] for m in old['Mounts']}
    for name in ['work','task']:
        shutil.copytree(HERE/name,dest/'code'/name,ignore=shutil.ignore_patterns('__pycache__','state','synthetic'))
    shutil.copy2(__file__,dest/'code/replay_segment.py')
    (dest/'output').mkdir()
    cmd=['docker','run','--rm','--network','none','--cpus','16','--memory','34g','--memory-swap','34g',
         '--pids-limit','4096','--shm-size','1g','-e','PM_NATIVE_SLOTS='+str(a.slots),'-e','REPLAY_MODE='+a.mode,
         '-e','PM_RECOVERY_HEAP=0','-e','PM_PERIODIC_BUILD=1','-e','PM_SCHEDULER='+a.scheduler,'-e','STOP_AFTER='+(a.stop_after or '')]
    for path in ['/workspace/verification/isabelle','/sel4-project/verification/l4v','/semantic-base','/parent-heaps']:
        cmd+=['-v',mounts[path]+':'+path+':ro']
    for name in ['code','inputs','output']:
        cmd+=['-v',str(dest/name)+':/'+name+('' if name=='output' else ':ro')]
    setup="""set -eu
cp -r /code/work /work
cp -r /code/task /task
cp /inputs/benchmark.json /task/
mkdir -p /run/native-gate /agent-home/.isabelle/etc
echo "$PM_NATIVE_SLOTS" >/run/native-gate/capacity
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_AGENT=replay PM_ATTEMPT=replay
cd /work
exec timeout "$1" python3 -B /code/replay_segment.py --inside"""
    save(dest/'output/config.json',dict(mode=a.mode,scheduler=a.scheduler,budget=a.budget,
                                      slots=a.slots,image=old['Image'],stop_after=a.stop_after))
    sp.run(cmd+[old['Image'],'bash','-c',setup,'segment',str(a.budget)],check=True)


if __name__=='__main__':
    inside() if sys.argv[1:]==['--inside'] else main()
