"""Replay the seven local substitutions through the frozen ProofMason checker.

From the worktree root: python3 -B docs/pm-v5/reuse-20261226/verify.py OUTPUT
Use a fresh output directory. Requires the archived campaign container and heap.
"""
from pathlib import Path
import csv
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess as sp
import sys
import time

HERE = Path(__file__).resolve().parent
RUN = HERE.parent.parent.parent / 'reports/proofmason-refine-reuse-a6-auto-8h-20261226-001'
SNAP = 'b774507d270d471b949d097b1b8ddbb7'
H = Path('state/refine')


def read(p):
    return json.loads(p.read_bytes())


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def write(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + '\n')


def block(aux, name):
    start, = re.finditer(r'(?m)^lemma '+re.escape(name)+r':', aux)
    following = re.search(r'(?m)^(?:lemma|lemmas|definition|abbreviation|declare|context)\b', aux[start.end():])
    assert following
    return start.start(), start.end()+following.start()


def prepare(out, targets, qualify=False):
    s = RUN/'work'/H
    data = read(s/'selected.json')
    lib = {'Library_'+hashlib.sha256(json.dumps(v, ensure_ascii=False, sort_keys=True).encode()).hexdigest():v
           for item in data.values() for v in item.get('libraries', [])}
    snap = s/'runs'/SNAP
    pinned = read(snap/'manifest.json')['inputs']
    assert len(pinned)==239 and all(data[k]==v for k,v in pinned.items())
    assert not set(targets).intersection(pinned)
    dest = out/'inputs'
    dest.mkdir(parents=True)
    for path, expected in read(RUN/'manifest.json').items():
        if path.startswith(('task/', 'work/')):
            assert sha(RUN/path)==expected, path
            to = dest/path
            to.parent.mkdir(exist_ok=True, parents=True)
            shutil.copy2(RUN/path, to)
    shutil.copyfile(s/'selected.json', dest/'selected.json')
    refs = list(csv.DictReader((HERE/'local-priority.csv').open()))
    assert len(refs)==7
    cases = {}
    diffs = []
    for t in targets:
        old = data[t]
        rows = [r for r in refs if r['target']==t]
        assert rows
        if qualify:
            assert targets==['c0180'] and len(rows)==1 and rows[0]['source']=='c0105'
        groups = [[]] + [[r] for r in rows] + ([rows] if len(rows)>1 else [])
        for group in ([rows] if qualify else groups):
            proposal = dict(old)
            label = 'control' if not group else group[0]['name'] if len(group)==1 else 'combined'
            name = t+'-'+label+('-qualified' if qualify else '')
            changes = []
            for r in group:
                n, p, m = r['name'], r['source'], r['source_name']
                src = (data if p in data else lib)[p]['aux']
                a,b = block(proposal['aux'], n)
                i,j = block(src, m)
                text = proposal['aux'][a:b]
                assert re.sub(r'\s+', ' ', text.replace(n,m,1)).strip()==re.sub(r'\s+', ' ',src[i:j]).strip(), n
                proposal['aux'] = proposal['aux'][:a]+proposal['aux'][b:]
                if qualify:
                    m = 'Goal_'+p+'.'+m
                uses = 0
                for key in ('aux','proof'):
                    proposal[key], count = re.subn(r"(?<![\w'])"+re.escape(n)+r"(?![\w'])", m, proposal[key])
                    uses += count
                assert uses == int(r['local_occurrences'])-1 > 0
                changes.append(dict(local=n, source=p, original=m, uses=uses, removed_lines=len(text.rstrip().splitlines())))
            assert proposal['imports']==old['imports'] and proposal.get('libraries')==old.get('libraries')
            cases[name] = dict(target=t, changes=changes)
            write(dest/(name+'.json'),{t:proposal})
            if label=='combined' or len(rows)==1 and group:
                for k in ('aux','proof'):
                    path = t+'/'+k
                    diffs.extend(difflib.unified_diff(old[k].splitlines(),proposal[k].splitlines(),
                                'original/'+path, 'reused/'+path, n=2, lineterm=''))
    (out/'changes.diff').write_text('\n'.join(diffs)+'\n')
    (dest/'cases.json').write_text(json.dumps(cases))
    old, = json.loads(sp.check_output(['docker','inspect',RUN.name]))
    mounts = {v['Destination']: v['Source'] for v in old['Mounts']}
    meta = dict(run=RUN.name,image=old['Image'],checkpoint=SNAP,heap=read(snap/'recovery.json'),
                benchmark=sha(dest/'task/benchmark.json'),selection=sha(dest/'selected.json'),
                harness=sha(RUN/'manifest.json'),cases=cases)
    write(out/'meta.json', meta)
    return dest, mounts, old['Image'], snap

def inside():
    results = Path('/results')
    inp = Path('/inputs')
    sp.run(['./pm','status'],check=True,stdout=sp.DEVNULL)
    shutil.copyfile(inp/'selected.json', H/'selected.json')
    warm = H/'runs'/SNAP
    warm.mkdir()
    for k in ('result.json','recovery.json'):
        shutil.copyfile(Path('/saved')/k,warm/k)
    shutil.copytree('/saved/heap',warm/'heap')
    start = time.monotonic()
    server = sp.Popen(['./pm','serve','--checkpoint',SNAP],stdout=sp.PIPE,text=True)
    line = server.stdout.readline().strip()
    if not line.startswith('/work/state/refine/services/'):
        raise RuntimeError('Could not start checker: '+line)
    folder = Path(line)
    try:
        for _ in range(300):
            if server.poll() is not None:
                raise RuntimeError('Resident failed')
            if (H/'service.json').exists():
                break
            time.sleep(1)
        else:
            raise TimeoutError('Checker startup')
        print('READY',round(time.monotonic()-start,2),flush=True)
        for name, spec in read(inp/'cases.json').items():
            t = spec['target']
            print('START', name, flush=True)
            proc = sp.run(['./pm','check-batch',str(inp/(name+'.json')),'--resident','--timeout','900'],
                          stdout=sp.PIPE,text=True,env=dict(os.environ,PM_ATTEMPT=name))
            run = proc.stdout[:32]
            if not re.fullmatch('[a-f0-9]{32}',run):
                raise RuntimeError(proc.stdout[-1500:])
            path = H/'runs'/run
            if not (path/'result.json').exists():
                raise RuntimeError(proc.stdout[-1500:])
            r = read(path/'result.json')
            log = (path/'diagnostic.log').read_bytes()
            assert read(path/'submission.json')==read(inp/(name+'.json'))
            assert r['roots']==[t] and not r.get('allow_partial')
            dst = results/name
            dst.mkdir()
            for f in ('result.json','diagnostic.log','manifest.json','submission.json'):
                shutil.copyfile(path/f,dst/f)
            write(dst/'receipt.json',dict(diagnostics=sha(dst/'diagnostic.log'),exit=proc.returncode,
                                          elapsed=round(time.monotonic()-start,3)))
            print('END',name,r['status'],r.get('target_seconds'),r.get('seconds'),r.get('loaded'),flush=True)
            if r['status']=='passed':
                assert (proc.returncode==0 and r['request_returncode']==0 and t in r['loaded']
                        and t not in (r.get('heap_reused') or []) and b'HARNESS_COMPLETE' in log)
            else:
                print(proc.stdout[-1500:],flush=True)
                if name.endswith('-control') or r.get('infrastructure_error'):
                    raise RuntimeError('Baseline or infrastructure failure')
    finally:
        (folder/'stop').touch()
        try:
            server.wait(timeout=40)
        except sp.TimeoutExpired:
            server.terminate()
        if (folder/'diagnostic.log').exists():
            shutil.copyfile(folder/'diagnostic.log',results/'service.log')


def main():
    out = Path(sys.argv[1]).resolve()
    qualify = sys.argv[2:]==['--qualified']
    targets = ['c0180'] if qualify else sys.argv[2:] or ['c0121','c0167','c0180']
    out.mkdir(parents=True)
    dest,mounts,image,snap = prepare(out,targets,qualify)
    results = out/'results'
    results.mkdir()
    cmd = ['docker','run','--rm','--network','none','--cpus','6','--memory','21g',
           '--memory-swap','21g','--pids-limit','1024','-e','PM_NATIVE_SLOTS=1',
           '-e','PM_IMAGE_DIGEST='+image]
    for path in ['/workspace/verification/isabelle','/sel4-project/verification/l4v','/semantic-base','/parent-heaps']:
        cmd += ['-v',str(Path(mounts[path]).resolve(strict=True))+':'+path+':ro']
    for file, mount in [(dest,'/inputs'), (snap,'/saved'), (Path(__file__).resolve(),'/verify.py')]:
        cmd += ['-v',str(file)+':'+mount+':ro']
    cmd += ['-v',str(results)+':/results']
    setup = """set -eu
cp -r /inputs/work /work
cp -r /inputs/task /task
mkdir -p /run/native-gate /agent-home/.isabelle/etc
python3 -I -B /task/capacity.py >/run/native-gate/capacity
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_AGENT=replay PM_ATTEMPT=replay
cd /work
python3 -B /verify.py --inside"""
    sp.run(cmd+[image,'bash','-c',setup],check=True)


if __name__=='__main__':
    inside() if sys.argv[1:]==['--inside'] else main()

