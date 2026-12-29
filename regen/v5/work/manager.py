"""Supervisor-owned checker services, independent of model turns."""
import collections
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

if __package__:
    from . import health, probe_manager, routing, schedule, pmtrace as tr
else:
    import health, probe_manager, routing, schedule, pmtrace as tr


def recommend(samples, versions, parents, minimum):
    """Intersect observed reloads with current, transitively versioned providers."""
    counts = collections.Counter()
    for sample in samples:
        counts.update(k for k,v in sample.items() if versions.get(k)==v)
    hot = {k for k,n in counts.items() if n >= minimum}
    # A checkpoint must never pull in a volatile ancestor through a stable leaf.
    while True:
        keep = {k for k in hot if set(parents[k]) <= hot}
        if keep == hot:
            return sorted(hot)
        hot = keep


def stop_idle(home):
    for ep, _, folder in routing.residents(home):
        if ep.name != 'service.json':
            continue
        with (folder/'client.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            # Taking client.lock proves that any pending marker is orphaned.
            (folder/'stop').touch()


def marginal_cost(sequence, heap, costs):
    # Separate live generations, including independent cold invocations.
    loaded = {}
    base = saved = 0.
    for gen, requested in sequence:
        live = loaded.setdefault(gen,{})
        for key, version in requested.items():
            if live.get(key)!=version:
                base += costs.get(key,0)
                if heap.get(key)==version:
                    saved += costs.get(key,0)
                live[key] = version
    return base, saved


def net_candidate(home, demand, parents, minimum, remaining):
    recent = routing.load(home/'reload-observations.json').get('recent',[])
    groups = collections.defaultdict(dict)
    costs = {}
    for row in recent:
        if row['status']!='passed':
            continue
        gen = row['generation']
        for key in row['loaded']:
            version = row['requested'].get(key)
            if demand.get(key)==version and key in demand and key in row['seconds']:
                groups[gen][key] = version
                costs[key] = min(costs.get(key,float('inf')),row['seconds'][key])
    hot = recommend(groups.values(),demand,parents,minimum)
    if not hot:
        return []
    heap = {k:demand[k] for k in hot}
    # Current demand and all compatible queued work use one generation.
    # Discount repeat demand across observed restarts by half.
    first = marginal_cost([('current',demand)],heap,costs)[1]
    repeats = list(groups.items())[:-1]
    projected = first + .5*marginal_cost(repeats,heap,costs)[1]
    build = max(first,10*len(hot))
    switch = 30*(1+len(repeats))
    queue = max(0,len(list((home/'resident-demands').glob('*.json')))-1)*build
    gain = projected-build-switch-queue
    tr.emit('heap_forecast',providers=hot,expected_saved_s=projected,build_s=build,
            switch_s=switch,queue_s=queue,net_s=gain,generations=len(groups))
    return hot if gain>0 and remaining>build+switch+queue+first else []


def choose_heap(home, demand):
    # Previously published images still require full validation in native.checkpoint.
    for image in sorted((home/'runs').glob('*/heap/*/PM_Warm'),key=lambda p:p.stat().st_mtime,reverse=True):
        run = image.parents[2]
        result = routing.load(run/'result.json')
        if (result.get('status')=='passed' and result.get('operation')=='checkpoint'
                and set(result['ids']) <= set(demand)):
            manifest = routing.load(run/'manifest.json')
            if not manifest:
                continue
            versions = routing.versions(result['ids'], manifest['inputs'])
            if not all(demand[k] == v for k,v in versions.items()):
                continue
            return run.name
    samples = routing.load(home/'reloads.json').get('recent',[])
    minimum = max(3,int(os.getenv('PM_HEAP_MIN_REUSE','3')))
    net = os.getenv('PM_HEAP_STRATEGY')=='net'
    if not net and (len(samples)<minimum or len(demand)<30):
        return None
    entries = routing.load(home/'selected.json')
    parents = {k:entries[k]['imports'] for k in demand if k in entries}
    if len(parents)!=len(demand) or any(not set(ps)<=demand.keys() for ps in parents.values()):
        return None
    remaining = float(os.environ['PM_MANAGER_UNTIL'])-time.monotonic()
    hot = (net_candidate(home,demand,parents,minimum,remaining) if net
           else recommend(samples,demand,parents,minimum))
    if not hot or (not net and (len(hot)<30 or remaining < max(1800,40*len(hot)))):
        return None
    candidate = tr.fingerprint({k:demand[k] for k in hot})
    if (home/('tried-'+candidate)).exists():
        return None
    (home/('tried-'+candidate)).touch()
    tr.emit('automatic_checkpoint', providers=hot, expected_reuse=minimum)
    r = subprocess.run([sys.executable,'native.py','checkpoint','--expected-reuse',str(minimum),*hot],
                       stdout=subprocess.PIPE,text=True)
    if not r.returncode:
        return r.stdout[:32]
    return None


def next_demand(home, running):
    # Serialize consumption with route(). The request remains live until the
    # service is ready or that job has actually taken another route.
    with (home/'routing.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        waiting = []
        service = next((s for ep,s,_ in routing.residents(home)
                        if ep.name == 'service.json'), None) if running else None
        for path in (home/'resident-demands').glob('*.json'):
            req = routing.load(path)
            token = req['job']
            if len(token) != 64 or not token.isalnum():
                continue
            job = routing.load(home/'jobs'/(token+'.json'))
            if job.get('state') not in ('queued','running'):
                path.unlink(missing_ok=True)
                continue
            if service:
                pinned = service['pinned']
                if not (set(pinned).intersection(req['roots']) or
                        any(k in pinned and pinned[k] != v for k,v in req['providers'].items())):
                    path.unlink(missing_ok=True)
                    continue
            waiting.append(req)
        if waiting and (not running or service):
            return min(waiting, key=lambda r: (r['first'], r['job']))['providers']


class ElasticProbe:
    # Keep the standalone replay policy. Supervised retirement covers all lanes.
    def __init__(self):
        self.proc = None
        self.next_sample = self.consecutive = 0

    def sample(self,home,now):
        if now < self.next_sample:
            return
        self.next_sample = now+10
        root = home.parent
        ages = []
        for p in root.glob('probe*/waiting-*'):
            try:
                if health.locked(p):
                    ages.append(time.time()-p.stat().st_mtime)
            except FileNotFoundError:
                continue
        if self.proc is not None:
            if self.proc.poll() is None:
                if probe_manager.enabled():
                    return
                lane = self.lane
                used = routing.load(lane/'forecast.json').get('last_request',0)
                if not ages and time.time()-max(used,self.started)>120:
                    with (lane/'lock').open('a') as lock:
                        try:
                            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                        except BlockingIOError:
                            return
                        if self.proc.poll() is None and not (lane/'request').exists():
                            (lane/'stop').touch()
                            tr.emit('elastic_probe_stop',lane=lane.name)
                return
            self.proc = None
            self.next_sample = now+60
            return
        self.consecutive = self.consecutive+1 if len(ages)>=2 and max(ages)>8 else 0
        if self.consecutive<2 or schedule.remaining()<180:
            return
        pool = routing.pool(home)
        if not pool['can_probe'] or any((home/'resident-demands').glob('*.json')):
            return
        if any(routing.load(p).get('state')=='queued' for p in (home/'jobs').glob('*.json')):
            return
        for i in range(2,pool['slots']+1):
            lane = root/f'probe-{i}'
            if probe_manager.enabled() and not probe_manager.can_add_lane(lane):
                continue
            if not health.locked(lane/'server.lock'):
                self.lane = lane
                self.started = time.time()
                self.proc = subprocess.Popen(['./pm','probe-server','--lane',str(i)])
                self.consecutive = 0
                tr.emit('elastic_probe_start',lane=lane.name,queued=len(ages))
                return


def release_reconstructed_slot(home):
    # A verified restore without prefix lanes can still leave a Resident in
    # the only slot. There is no Resident manager in this configuration.
    rec = routing.load(home/'reconstruction-clock.json')
    if rec.get('verified') and any(ep.name == 'service.json' and d.name == rec.get('resident')
                                   for ep, _, d in routing.residents(home)):
        stop_idle(home)


def manage(home):
    proc = None
    autoscale = ElasticProbe() if os.getenv('PM_ELASTIC_PROBE')=='1' and not probe_manager.enabled() else None
    recovery = routing.load(home/'reconstruction-clock.json') if schedule.enabled() else {}
    adopted = recovery.get('resident') if recovery.get('verified') else None
    if adopted:
        tr.emit('resident_handoff',checker_id=adopted)
    retry = 0
    warm = None
    skip_heap = False
    while True:
        time.sleep(.5)
        if proc is not None and proc.poll() is not None:
            if proc.returncode:
                retry = time.monotonic()+5
                skip_heap = bool(warm)
                tr.emit('managed_resident_exit',returncode=proc.returncode,checkpoint_id=warm)
            proc = None
        if adopted and not any(d.name==adopted for _,_,d in routing.residents(home)):
            adopted = None
        if (proc or adopted) and any(ep.name=='service.json' and (d/'pending').exists()
                and not health.locked(d/'client.lock') for ep,_,d in routing.residents(home)):
            stop_idle(home)
        if schedule.admitted(home):
            # Only the builder holding the generation lease may drain a Resident.
            continue
        if health.paused():
            continue
        if autoscale:
            autoscale.sample(home,time.monotonic())
        demand = next_demand(home, proc is not None or bool(adopted))
        if demand is None or time.monotonic() < retry:
            continue
        if proc or adopted:
            skip_heap = True
            stop_idle(home)
            continue
        # An already running manual server owns this lane.
        if health.locked(home/'service.lock'):
            continue
        warm = None
        if not skip_heap:
            try:
                warm = choose_heap(home,demand)
            except (ValueError, KeyError, OSError) as exc:
                tr.emit('checkpoint_unavailable', reason=type(exc).__name__)
        skip_heap = False
        if schedule.admitted(home):
            continue
        cmd = [sys.executable,'native.py','serve']
        if warm:
            cmd.extend(['--checkpoint',warm])
        proc = subprocess.Popen(cmd)


if __name__=='__main__':
    home = Path('state/refine')
    home.mkdir(parents=True,exist_ok=True)
    if probe_manager.enabled():
        probes = probe_manager.ProbeManager(home, ElasticProbe() if os.getenv('PM_ELASTIC_PROBE')=='1' else None)
        if health.capacity() == 1:
            # Do not advertise Resident routing on the only available slot.
            release_reconstructed_slot(home)
            probes.run()
            sys.exit(0)
        # A synchronous checkpoint in choose_heap must not block Probe recovery.
        threading.Thread(target=probes.run, daemon=True).start()
    with (home/'manager.lock').open('a') as fd:
        fcntl.flock(fd,fcntl.LOCK_EX | fcntl.LOCK_NB)
        manage(home)
