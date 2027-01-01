set -eu
python3 -u - <<'PY'
from pathlib import Path
import json, subprocess as sp, time, concurrent.futures, threading

x = Path('/baseline.jsonl').exists()
a,b = ('x0079','x0237') if x else ('map','set')
p = 'rfl' if x else 'Std.DHashMap.isEmpty_empty'
aux = ('public theorem qaHelper (x : Val) (env : List Val) : envGet (x :: env) 0 = x := rfl'
       if x else 'theorem qaHelper : True := True.intro')
q = 'qaHelper x env' if x else 'by\n  have h := qaHelper\n  exact Std.HashMap.isEmpty_empty'
for name,text in dict(p=p,alt='by exact '+p,aux=aux,q=q,bad='by exact False.elim',
                      hole='by sorry').items():
    Path(name).write_text(text)

def run(args, error=None):
    r=sp.run(['./pm',*args.split()],capture_output=True,text=True,timeout=240)
    print(args,r.returncode,(r.stderr or r.stdout).strip()[:125])
    if error is None:
        assert r.returncode==0, r.stderr
    else:
        assert r.returncode==1 and error.lower() in r.stderr.lower(),r.stderr
    return r.stdout

def key(args):
    return run(args).split()[0]

def start(cmd,name):
    proc=sp.Popen(['./pm',*cmd.split()])
    for _ in range(1800):
        if list(Path('state').glob('*/'+name+'.sock')):
            return proc
        assert proc.poll() is None
        time.sleep(.1)
    raise RuntimeError(cmd)

def stop(proc,cmd):
    run('stop '+cmd)
    assert proc.wait(timeout=15)==0

def race(keys):
    gate=threading.Barrier(2)
    def submit(k):
        gate.wait()
        return sp.run(['./pm','accept',k,'--replace'],capture_output=True,text=True,timeout=30)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        res=list(pool.map(submit,keys))
    assert sorted(r.returncode for r in res)==[0,1],res
    assert 'selection changed' in ''.join(r.stderr for r in res)
    winner=next(k for k,r in zip(keys,res) if r.returncode==0)
    assert json.loads(run('export'))==json.loads(run('inspect '+winner))['batch']
    print('PASS atomic replacement, one winner')

seed=key(f'check {a} p --aux aux')
run('accept '+seed)
cp=key(f'checkpoint {a} --expected-reuse 4')
probe=start('probe-server','probe.1')
resident=start('serve --checkpoint '+cp,'resident.1')
assert json.loads(run('resources'))['free']==2
extra=start('probe-server --long --lane 3','probe-long.3')
fourth=start('serve --lane 4','resident.4')
assert json.loads(run('resources'))['free']==0
run(f'check {a} p --timeout 1','checker timeout')
fifth=sp.Popen(['./pm','check',a,'p'],stdout=sp.PIPE,text=True)
time.sleep(1)
assert fifth.poll() is None and json.loads(run('resources'))['free']==0
stop(fourth,'resident --lane 4')
assert fifth.wait(timeout=180)==0
assert json.loads(run('resources'))['free']==1
stop(extra,'probe-long --lane 3')
print('PASS shared slots, timeout and release')

def matrix(goal,file,opts='',error=None):
    receipt=None
    for cmd,flag in [('probe',''),('check','--resident'),('check','')]:
        out=run(f'{cmd} {goal} {file} {opts} {flag}',error)
        if error is None and cmd=='check':
            receipt=out.split()[0]
    return receipt

dep='--dep '+a
old=matrix(b,'q',dep)
assert json.loads(run(f'probe {b} q {dep}'))['reuse']==2
matrix(b,'bad',dep,'type mismatch')
matrix(b,'hole',dep,'unsupported')
race([key(f'check {a} {f} --resident') for f in ['p','alt']])
run('accept '+old,'selection changed')
matrix(b,'q',dep,'qaHelper')
assert list(json.loads(run('export')))==[a]
print('PASS stale receipt and hot dependency invalidation')
run('accept '+key(f'check {a} p --aux aux --resident')+' --replace')
valid=matrix(b,'q',dep)
run('accept '+valid)
before=run('export')
matrix(a,'p','','qaHelper')
assert run('export')==before
print('PASS downstream recheck and failure recovery')
stop(probe,'probe')
stop(resident,'resident')
assert json.loads(run('resources'))['free']==4
run('build' if x else 'build --full')
print('LEAN_INTEGRITY_OK')
PY
