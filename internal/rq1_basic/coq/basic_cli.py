"""Basic session commands. State belongs to one immutable task."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import sys
import uuid
import time

from contracts import plan


TASK = Path('/task/benchmark.json')
SPEC = json.loads(TASK.read_bytes())
if SPEC.get('format') != 'coq-sekvm-v1':
    raise ValueError('expected Coq in-place contracts')
import coq_backend as backend
MODULE_BATCH = getattr(backend,'MODULE_BATCH',False)
GOALS = {g['id']:g for g in SPEC['contracts']}
if len(GOALS)!=len(SPEC['contracts']) or not all(re.fullmatch('[A-Za-z][A-Za-z0-9_]*',k) for k in GOALS):
    raise ValueError('invalid task identifiers')
def binding():
    h = hashlib.sha256(TASK.read_bytes())
    for name in ('pm','basic_cli.py','contracts.py','partial.py','coq_backend.py','query.py'):
        h.update(Path(__file__).with_name(name).read_bytes())
    return h.hexdigest()[:16]


STATE = Path('/work/state')/binding()
STATE.mkdir(parents=True,exist_ok=True)
SELECTED = STATE/'selected.json'


SLOTS = 4


def try_slot(i):
    lock = (STATE / f'checker-{i}.lock').open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return None
    return lock


def occupied_slots():
    occupied = []
    for i in range(1, SLOTS + 1):
        lock = try_slot(i)
        if lock is None:
            occupied.append(i)
        else:
            lock.close()
    return occupied


@contextlib.contextmanager
def checker_slot():
    # Services retain one slot for their lifetime, including checkpoint loading.
    while True:
        for i in range(1, SLOTS + 1):
            lock = try_slot(i)
            if lock is not None:
                with lock:
                    yield
                return
        time.sleep(0.05)


def write(path,data):
    tmp = path.with_suffix('.'+uuid.uuid4().hex)
    tmp.write_text(json.dumps(data,sort_keys=True))
    tmp.replace(path)


def selection():
    return json.loads(SELECTED.read_bytes()) if SELECTED.exists() else {}


def receipt(key):
    if not re.fullmatch('[0-9a-f]{32}',key):
        raise ValueError('invalid run')
    return json.loads((STATE/(key+'.run')).read_bytes())


def record(kind, **data):
    key=uuid.uuid4().hex
    write(STATE/(key+'.run'),dict(kind=kind,**data))
    print(key,kind,','.join(data.get('batch',{})))
    return key


def closure(batch, keys):
    out={}
    def visit(k):
        if k not in out:
            if k not in batch:
                raise ValueError('missing dependency '+k)
            out[k]=batch[k]
            for dep in batch[k]['imports']:
                visit(dep)
    for k in keys:
        visit(k)
    return plan(SPEC,out) if out else []


def timeout(*_):
    raise TimeoutError('checker timeout')


@contextlib.contextmanager
def local():
    w=backend.Worker(SPEC)
    try:
        yield w.run
    finally:
        w.close()


def endpoint(name,lane):
    return str(STATE/(name+'.'+str(lane)+'.sock'))


def call(addr, **data):
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(addr)
        s.sendall(json.dumps(data).encode()+b'\n')
        res=json.loads(s.makefile('rb').readline())
        if 'error' in res:
            raise ValueError(res['error'])
        return res


def service(addr, checkpoint):
    with open(addr+'.lock','a') as lock, socket.socket(socket.AF_UNIX) as sock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with checker_slot(), local() as run:
            return serve_locked(addr, checkpoint, sock, run)


def serve_locked(addr, checkpoint, sock, run):
    if checkpoint:
        r=receipt(checkpoint)
        if r['kind']!='checkpoint':
            raise ValueError('not a checkpoint')
        run(plan(SPEC,r['batch']))
    Path(addr).unlink(missing_ok=True)
    sock.bind(addr)
    sock.listen()
    print('READY',addr,flush=True)
    try:
        while True:
            conn,_=sock.accept()
            with conn:
                try:
                    conn.settimeout(10)
                    req=json.loads(conn.makefile('rb').readline())
                    if req.get('stop'):
                        conn.sendall(b'{}\n')
                        return
                    signal.alarm(req.pop('seconds'))
                    res=run(**req)
                except TimeoutError:
                    raise
                except Exception as e:
                    res={'error':str(e)}
                finally:
                    signal.alarm(0)
                with contextlib.suppress(BrokenPipeError):
                    conn.sendall(json.dumps(res).encode()+b'\n')
    finally:
        Path(addr).unlink(missing_ok=True)


def arguments():
    p=argparse.ArgumentParser()
    sub=p.add_subparsers(dest='cmd',required=True)
    for c in ['list','show','resources','status','inspect','probe-server','serve','stop',
              'probe','check','check-batch','checkpoint','accept','generate','build','export']:
        s=sub.add_parser(c)
        if c in ('show','check','probe'):
            s.add_argument('id',choices=GOALS,nargs='?' if c=='probe' else None)
        if c=='show':
            s.add_argument('--statement',action='store_true')
        if c=='status':
            s.add_argument('--limit',type=int,default=10)
        if c in ('inspect','accept'):
            s.add_argument('run')
        if c=='accept':
            s.add_argument('--replace',action='store_true')
        if c=='serve':
            s.add_argument('--checkpoint')
        if c=='stop':
            s.add_argument('service',choices=['resident','probe','probe-long'])
        if c in ('serve','stop','check','check-batch','probe','probe-server'):
            s.add_argument('--lane',type=int,default=1,choices=range(1,65),metavar='N')
        if c in ('probe','probe-server'):
            s.add_argument('--long',action='store_true')
        if c in ('check','probe'):
            s.add_argument('file',nargs='?')
            s.add_argument('--aux')
            s.add_argument('--dep',action='append',default=[],choices=GOALS)
        if c=='probe':
            s.add_argument('--raw',action='store_true')
            s.add_argument('--base',action='store_true')
            s.add_argument('--prefix')
            s.add_argument('--target',choices=GOALS)
            s.add_argument('--purpose',choices=['proof','helper','query','diagnostic'])
            s.add_argument('--warm-prefix',action='store_true')
            s.add_argument('--step-cache',action=argparse.BooleanOptionalAction,default=True)
        if c in ('check','check-batch'):
            s.add_argument('--resident',action='store_true')
        if c=='check-batch':
            s.add_argument('file')
            if MODULE_BATCH:
                s.add_argument('--resume')
                s.add_argument('--group-size',type=int,default=12)
        if c in ('check-batch','accept'):
            s.add_argument('--partial',action='store_true')
        if c=='checkpoint':
            s.add_argument('providers',nargs='+',choices=GOALS)
            s.add_argument('--expected-reuse',required=True,type=int)
        if c in ('generate','build'):
            s.add_argument('--full',action='store_true')
        if c in ('check','check-batch','checkpoint','build','probe'):
            s.add_argument('--timeout',type=int,default=1800 if MODULE_BATCH else 120)
    return p.parse_args()


def main(a):
    c=a.cmd
    selected=selection()
    if c=='list':
        for k,g in GOALS.items():
            print(k,g['name'],'selected' if k in selected else 'open')
        return
    if c=='show':
        print(GOALS[a.id]['statement'] if a.statement else json.dumps(GOALS[a.id]))
        return
    if c=='resources':
        occupied = occupied_slots()
        print(json.dumps(dict(slots=SLOTS, occupied=occupied, free=SLOTS-len(occupied), services=[p.stem for p in STATE.glob('*.sock')],
            cgroup={k:p.read_text().strip() for k in ('memory.current','memory.max','cpu.max','memory/memory.usage_in_bytes',
                      'memory/memory.limit_in_bytes','cpu/cpu.cfs_quota_us','cpu/cpu.cfs_period_us')
                    if (p:=Path('/sys/fs/cgroup')/k).exists()})))
        return
    if c=='status':
        for p in sorted(STATE.glob('*.run'),key=lambda p:p.stat().st_mtime_ns,reverse=True)[:a.limit]:
            r=receipt(p.stem)
            print(p.stem,r['kind'],list(r.get('batch',{})))
        return
    if c=='inspect':
        print(json.dumps(receipt(a.run)))
        return
    if c=='accept':
        r=receipt(a.run)
        if (r.get('failures') or r.get('pending')) and not a.partial:
            raise ValueError('partial receipt requires --partial')
        if r['kind'] not in ('check','check-batch'):
            raise ValueError('only checked proposals can be selected')
        with open(STATE/'lock','a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            current=selection()
            if r['base']!=current:
                if MODULE_BATCH:
                    raise ValueError('selection changed, recheck combined modules')
                # Concurrent additions commute only when they do not consume a replacement.
                if any(current.get(k)!=v for k,v in r['base'].items()) or current.keys() & r['batch'].keys():
                    raise ValueError('selection changed, recheck')
            if current.keys() & r['batch'].keys() and not a.replace:
                raise ValueError('use --replace')
            write(SELECTED,current|r['batch'])
        return
    if c=='stop':
        return call(endpoint(a.service,a.lane),stop=True)
    if c in ('serve','probe-server'):
        kind='resident' if c=='serve' else ('probe-long' if a.long else 'probe')
        return service(endpoint(kind,a.lane),getattr(a,'checkpoint',None))
    if c in ('generate','build') and a.full and selected.keys()!=GOALS.keys():
        raise ValueError('incomplete selection')
    if c=='export':
        print(json.dumps(selected,sort_keys=True))
        return
    if c=='generate':
        ordered=[] if MODULE_BATCH and not selected else plan(SPEC,selected)
        for name,src in backend.sources(SPEC,ordered).items():
            print("(* "+name+" *)",src,sep='\n')
        return
    if a.timeout<=0:
        raise ValueError('timeout must be positive')
    signal.alarm(a.timeout)
    try:
        if c == 'probe' or getattr(a, 'resident', False):
            return check_command(a, selected)
        with checker_slot():
            return check_command(a, selection())
    finally:
        signal.alarm(0)


def check_command(a, selected):
    c = a.cmd
    if c in ('probe','check'):
        proof=Path(a.file).read_text() if a.file else ('' if c=='probe' and a.warm_prefix else sys.stdin.read())
        aux=Path(a.aux).read_text() if a.aux else ''
        if c=='probe':
            if a.base and a.dep:
                raise ValueError('base excludes dependencies')
            if a.prefix:
                aux=Path(a.prefix).read_text()+'\n'+aux
            if a.raw or a.warm_prefix:
                if aux:
                    raise ValueError('raw/warm only support selected providers')
                ordered=closure(selected,a.dep)
            else:
                if not a.id:
                    raise ValueError('missing target')
                ordered=closure(selected,a.dep)+[(GOALS[a.id],dict(aux=aux,proof=proof,imports=a.dep))]
            options={}
            if MODULE_BATCH:
                active={} if a.base else dict(selected)
                if not (a.raw or a.warm_prefix):
                    active[a.id]=ordered[-1][1]
                ordered=plan(SPEC,active) if active else []
                options['target']=a.id
                options['diagnostic']=a.raw or a.warm_prefix
                if (a.raw or a.warm_prefix) and not a.id:
                    raise ValueError('Coq query requires target')
            elif not (a.raw or a.warm_prefix):
                candidate = dict(selected)
                candidate[a.id] = ordered[-1][1]
                dependents = {a.id}
                for goal, item in plan(SPEC, candidate):
                    if dependents.intersection(item['imports']):
                        dependents.add(goal['id'])
                        call(endpoint('probe-long' if a.long else 'probe',a.lane),
                             ordered=closure(candidate,[goal['id']]), cache=a.step_cache, seconds=a.timeout)
            result=call(endpoint('probe-long' if a.long else 'probe',a.lane),ordered=ordered,
                        query=proof if a.raw else '',cache=a.step_cache,seconds=a.timeout,**options)
            print(json.dumps(dict(result,target=a.target or a.id,purpose=a.purpose)))
            return
        batch={a.id:dict(aux=aux,proof=proof,imports=a.dep)}
    elif c=='check-batch':
        batch=json.loads(Path(a.file).read_bytes())
        if MODULE_BATCH:
            batch=backend.normalize(batch)
        if not batch:
            raise ValueError('empty batch')
    elif c=='checkpoint':
        batch={g['id']:i for g,i in closure(selected,a.providers)}
        if MODULE_BATCH:
            batch=selected
        with local() as run:
            run(plan(SPEC,batch))
        record(c,batch=batch,expected_reuse=a.expected_reuse)
        return
    else:
        batch=selected
    if c=='check-batch' and MODULE_BATCH and a.resume and not a.partial:
        raise ValueError('resume requires --partial')
    if c=='check-batch' and MODULE_BATCH and a.partial:
        from partial import verify as verify_groups
        previous=receipt(a.resume) if a.resume else None
        def save(data):
            key=uuid.uuid4().hex
            write(STATE/(key+'.run'),data)
            a.progress=key
            print('progress',key,'checked',len(data['batch']),'pending',len(data['pending']),
                  file=sys.stderr,flush=True)
        def grouped(run):
            return verify_groups(SPEC,selected,batch,run,save,previous,a.group_size)
        if a.resident:
            passed,errors=grouped(lambda seq: call(endpoint('resident',a.lane),ordered=seq,seconds=a.timeout))
        else:
            with local() as run:
                passed,errors=grouped(run)
        record(c,batch=passed,base=selected,failures=errors)
        return
    combined=selected|batch
    ordered=plan(SPEC,combined)
    keys=set(batch)
    for g,item in ordered:
        if keys.intersection(item['imports']):
            keys.add(g['id'])
    failures={}
    partial=getattr(a,'partial',False)
    if partial and selected.keys() & batch.keys():
        raise ValueError('partial replacement is unsupported')
    def verify(run):
        if MODULE_BATCH:
            result=run(ordered)
            print('checked',result['checked'],'reuse',result['reuse'],file=sys.stderr)
            return
        for g,_ in ordered:
            if g['id'] in keys:
                try:
                    result=run(closure(combined,[g['id']]))
                except ValueError as e:
                    if not partial:
                        raise
                    failures[g['id']]=str(e)
                    continue
                print(g['id'],'reuse',result['reuse'],file=sys.stderr)
    if c=='build' and MODULE_BATCH:
        backend.compile_modules(SPEC,ordered)
        record(c,batch=batch,base=selected)
        return
    if getattr(a,'resident',False):
        verify(lambda seq:call(endpoint('resident',a.lane),ordered=seq,seconds=a.timeout))
    else:
        with local() as run:
            verify(run)
    if c=='build':
        backend.compile_modules(SPEC,ordered)
    passed={k:v for k,v in batch.items() if k not in failures}
    if not passed:
        raise ValueError(failures)
    record(c,batch=passed,base=selected,failures=failures)


if __name__=='__main__':
    signal.signal(signal.SIGALRM,timeout)
    try:
        args=arguments()
        main(args)
    except Exception as exc:
        if getattr(globals().get("args"),"progress",None):
            print(args.progress,'check-batch unfinished',flush=True)
        if getattr(globals().get("args"),"cmd",None)=="probe":
            print(json.dumps(dict(ok=False,error=str(exc),kind=type(exc).__name__,target=args.id)))
        print('error:',exc,file=sys.stderr)
        sys.exit(1)
