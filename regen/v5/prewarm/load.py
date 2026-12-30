"""Budgeted reconstruction. No model, accept, build or worker."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import json
import os
import subprocess as sp
import sys
import tempfile
import time

sys.path.insert(0, '/work')
import health
import manager
import routing
from native import Inventory, libraries, tr

STATE = Path('/work/state')
HOME = STATE/'refine'
PM = ['/work/pm']
children = []


def read(p):
    return json.loads(p.read_bytes())


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def spawn(*args):
    proc = sp.Popen(PM+list(args), stdin=sp.DEVNULL, stdout=sys.stderr)
    children.append(proc)
    return proc


def await_ready(test, seconds=360):
    end = time.monotonic()+seconds
    while not test():
        check(all(child.poll() is None for child in children), 'A service exited during reconstruction')
        check(time.monotonic() < end, 'Service startup timed out')
        time.sleep(.25)


def prefix_plan(old, paths):
    keep = set(old)
    parents = {p for path in paths.values() for p in path[:-1]}
    leaves = [key for key in reversed(old) if key not in parents]
    gaps = [key for key in leaves if not keep.issuperset(paths[key])]
    closure = {p for key in gaps for p in paths[key]}
    touch = [key for key in reversed(old) if key in closure] if len(keep|closure)>128 else []
    return gaps+touch+[key for key in leaves if key not in closure]


def restore_prefixes(lane, number):
    began = time.monotonic()
    directory = STATE/lane
    old = read(directory/f'prefixes.json.previous.{number}')['keys']
    check(len(set(old)) == len(old) <= 128, 'Invalid Probe cache hints')
    needed = set(old)
    found = {}
    for p in directory.glob('*/input'):
        raw = p.read_text()
        if len(raw) < 34 or raw[33] not in '01':
            continue
        parts = raw[34:].split(chr(1))[:-1]
        for i in range(1,len(parts)+1):
            key = tr.fingerprint([raw[33],parts[:i]])
            if key in needed:
                found[key] = raw[33],parts[:i]
        if found.keys() == needed:
            break
    check(found.keys() == needed, 'Missing input for archived prefix')
    generation = routing.generation(directory)
    with tempfile.TemporaryDirectory() as tmp:
        def replay(key, retry=0):
            ctx, parts = found[key]
            args = PM+['probe','--raw','--purpose','diagnostic']
            args.append('--long' if lane == 'probe-long' else '--warm-prefix')
            if ctx == '0':
                args.append('--base')
            for i,part in enumerate(parts):
                check(part.endswith('\n'), 'Bad prefix boundary')
                path = Path(tmp)/str(i)
                path.write_text(part[:-1])
                args.extend(['--prefix',str(path)])
            # The old body is never executed. A blank final command only tests
            # the exact archived state, without exploring any new proof.
            r = sp.run(args,env=dict(os.environ,PM_RECOVERY_LANE=lane),input='\n',text=True,stdout=sp.PIPE,timeout=260)
            run = r.stdout.split()[0]
            diag = directory/run/'diagnostic.log'
            check(diag.is_file() and routing.generation(directory)==generation, 'Wrong lane or generation')
            trace = diag.read_text()
            matched = f'PROBE_PREFIX {run} 1 hit' in trace
            stored = f'PROBE_STORED {run} {len(parts)}\n' in trace
            if r.returncode and 'PROBE_ERROR Timeout' in trace and retry < 3:
                # Each completed segment survives a body timeout.
                return replay(key, retry+1)
            check(r.returncode==0 and (matched or stored), f'{lane} prefix {key} failed in {run}')
            return matched
        # Materialize gaps before the cache is full. Refresh only the
        # required entries of that subtree, leaving transient ancestors at
        # the LRU end before loading the remaining self-contained branches.
        paths = {key:[tr.fingerprint([ctx,parts[:i]]) for i in range(1,len(parts)+1)]
                 for key,(ctx,parts) in found.items()}
        plan = prefix_plan(old,paths)
        for key in plan:
            replay(key)
        for attempt in range(3):
            hits = [replay(key) for key in reversed(old)]
            if all(hits):
                break
        check(all(hits), 'Not all archived prefixes hit in a single pass')
        check(read(directory/'prefixes.json')['keys']==old, 'Probe prefix order mismatch')
    print(lane,'validated',len(old),file=sys.stderr,flush=True)
    return dict(count=len(old),generation=generation,keys_sha256=tr.fingerprint(old),
                priming_requests=len(plan),passes=attempt+1,seconds=round(time.monotonic()-began,3))


def candidates(inv, cp, selected):
    options = []
    for key, digests in cp.get('recovery',{}).get('heaps',{}).items():
        if len(key)!=32 or any(c not in '0123456789abcdef' for c in key):
            continue
        folder = inv.runs/key
        try:
            if (set(digests) not in ({'manifest.json','result.json'},
                                     {'manifest.json','result.json','recovery.json'}) or
                    any((folder/k).is_symlink() or hashlib.sha256((folder/k).read_bytes()).hexdigest()!=v
                        for k,v in digests.items())):
                continue
            result = read(folder/'result.json')
            inputs = read(folder/'manifest.json')['inputs']
            if (result['status']=='passed' and result['run']==key and inputs
                    and set(inputs)==set(result['ids']) and inputs.items()<=selected.items()
                    and (result['operation']=='checkpoint' or
                         (result['operation']=='build' and 'recovery.json' in digests))):
                options.append((len(inputs),key))
        except (OSError,ValueError,KeyError,TypeError):
            continue
    return [key for _,key in sorted(options,reverse=True)]


def start_resident(inv,cp,selected):
    # The serving process rehashes source closure, parent and heap under a
    # shared lease and checks every pinned theory in ML before publishing.
    for key in [*candidates(inv,cp,selected),None]:
        resident = spawn('serve',*(['--checkpoint',key] if key else []))
        end = time.monotonic()+360
        while resident.poll() is None and time.monotonic()<end:
            endpoint = routing.load(HOME/'service.json')
            if endpoint and endpoint.get('pid')==resident.pid:
                check(endpoint['checkpoint']==key,'Wrong checkpoint generation')
                return resident,Path(endpoint['path']),endpoint['pinned'],key
            time.sleep(.2)
        check(resident.poll() is not None,'Resident startup timed out')
        children.remove(resident)
        tr.emit('recovery_heap_rejected',checkpoint_id=key)
    raise RuntimeError('No live Resident after cold fallback')


def main():
    began = float(os.getenv('PM_RECOVERY_START',time.monotonic()))
    cp = read(Path('/log/resume.json'))
    inv = Inventory()
    selected = inv.selected()
    check(len(selected)==cp['verified_targets'] and selected, 'Missing verified targets')
    frozen = ('selected',) if Path('/task/verification-only').is_file() else ('selected', 'board')
    for filename in frozen:
        check(hashlib.sha256((HOME/(filename+'.json')).read_bytes()).hexdigest()==cp[filename+'_sha256'],
              'Checkpoint changed before reconstruction')
    check(hashlib.sha256(Path('/task/benchmark.json').read_bytes()).hexdigest()==cp['benchmark_sha256'],
          'Benchmark changed')
    _, ordered = inv.sources(selected, sorted(selected))
    versions = routing.versions(ordered,selected)
    libs = {name for item in selected.values() for name in libraries(item)}
    probes = {}
    archived = cp.get('recovery',{}).get('probes',{})
    names = {'probe','probe-long'} | archived.keys()
    available = {'probe','probe-long',*(f'probe-{i}' for i in range(2,health.capacity()+1))}
    check(names<=available,'Invalid archived Probe lane')
    for lane in sorted(names):
        path = STATE/lane/f"prefixes.json.previous.{cp['invocations']}"
        expected = cp.get('recovery',{}).get('probes',{}).get(lane)
        if expected:
            check(path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest()==expected,
                  'Archived prefix list changed')
        if path.is_file():
            probes[lane] = path
    check(len(probes)+1<=health.capacity(),'Insufficient slots for the archived service topology')
    limit = Path('/sys/fs/cgroup/memory.max')
    if limit.exists() and limit.read_text().strip()!='max':
        required = health.reservation('resident',10500)+len(probes)*health.reservation('probe',0)+2
        check(int(limit.read_text())>=required*health.GIB,'Insufficient memory for service topology')
    resident,service,pinned,heap = start_resident(inv,cp,selected)
    check(pinned.items()<=versions.items(),'Heap version mismatch')
    startup = time.monotonic()-began
    missing = {k:v for k,v in selected.items() if k not in pinned}
    run = formal = None
    if missing:
        with tempfile.NamedTemporaryFile('w',suffix='.json',delete=False) as stream:
            json.dump(missing,stream)
            delta = Path(stream.name)
        formal = sp.Popen(PM+['check-batch',str(delta),'--resident','--timeout','9000'],
                          stdout=sp.PIPE,text=True,stdin=sp.DEVNULL)
    for lane in probes:
        flags = [] if lane=='probe' else ['--long'] if lane=='probe-long' else ['--lane',lane[6:]]
        spawn('probe-server',*flags)
    def restore(lane):
        log = STATE/lane/'server.log'
        await_ready(lambda: log.exists() and b'PROBE_READY' in log.read_bytes())
        return restore_prefixes(lane,cp['invocations'])
    with ThreadPoolExecutor(max_workers=max(1,len(probes))) as pool:
        pending = {lane:pool.submit(restore,lane) for lane in probes}
        if formal:
            try:
                out,_ = formal.communicate(timeout=9200)
            finally:
                delta.unlink(missing_ok=True)
            check(formal.returncode==0, 'Resident delta replay failed')
            run = out.split()[0]
            folder = HOME/'runs'/run
            result = read(folder/'result.json')
            check(result['status']=='passed' and result['request_returncode']==0 and
                  result['service']==str(service) and set(result['loaded'])==missing.keys(), 'Incomplete receipt')
            subset,order = inv.sources(selected,sorted(missing))
            check(read(folder/'manifest.json')['inputs']=={k:selected[k] for k in order} and
                  all((folder/'repo'/k).read_bytes()==v for k,v in subset.items()), 'Rebuilt inputs changed')
        resident_seconds = time.monotonic()-began
        lanes = {lane:task.result() for lane,task in pending.items()}
    check(read(service/'cost.json')['versions']==versions, 'Resident version mismatch')
    check(all(child.poll() is None for child in children), 'Lost service')
    check(any(d==service and ep.name=='service.json' for ep,_,d in routing.residents(HOME)),
          'Resident generation lost before handoff')
    check(all(health.live_probe(STATE/k,v['generation']) for k,v in lanes.items()),'Lost Probe')
    for filename in frozen:
        check(hashlib.sha256((HOME/(filename+'.json')).read_bytes()).hexdigest()==cp[filename+'_sha256'],
              'Checkpoint mutated during reconstruction')
    # A frozen legacy work tree has no scheduling module.
    if Path('/work/schedule.py').is_file():
        import schedule
        schedule.save(HOME/'reconstruction-clock.json', dict(verified=True,
                      active_elapsed=cp['consumed_seconds']+time.monotonic()-began, resident=service.name,
                      versions=versions))
    print(json.dumps(dict(targets=len(selected),libraries=len(libs),resident=service.name,
                          replay=run,probes=lanes,heap=heap,pinned=len(pinned),rechecked=len(missing),
                          heap_sha256=cp.get('recovery',{}).get('objects',{}).get(heap,{}).get('sha256'),
                          selection_hash=tr.fingerprint(versions),startup_s=round(startup,3),
                          resident_ready_s=round(resident_seconds,3))),flush=True)
    legacy = not Path('/work/schedule.py').is_file() or not schedule.enabled()
    if legacy:
        # Frozen baseline versions before the common lease protocol still rely on this watcher.
        lock_driven = not Path('/work/schedule.py').is_file() or not hasattr(schedule, 'blocked')
        while resident.poll() is None:
            legacy_build = lock_driven and health.locked(HOME/'build.lock')
            if legacy_build or ((service/'pending').exists() and not health.locked(service/'client.lock')):
                manager.stop_idle(HOME)
            time.sleep(.5)
    else:
        # The campaign manager handles abandoned requests after handoff.
        # Remain the process parent until the last restored Probe exits.
        while any(child.poll() is None for child in children):
            time.sleep(.5)


if __name__=='__main__':
    main()
