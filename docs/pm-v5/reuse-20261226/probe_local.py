"""Measure the frozen proof fragment in a disposable Arch context with and without its provider."""
from pathlib import Path
import sys
import subprocess as sp
import time
import re
import csv
import json

from verify import prepare, HERE, read, block, write, sha


def materialize(dest):
    sel = read(dest/'selected.json')
    spec = {v['id']:v for v in read(dest/'task/benchmark.json')['contracts']}
    lib = {}
    import hashlib
    for item in sel.values():
        for v in item.get('libraries', []):
            lib['Library_'+hashlib.sha256(json.dumps(v, sort_keys=True, ensure_ascii=False).encode()).hexdigest()] = v
    tests = []
    with (HERE/'local-priority.csv').open() as inp:
        for r in csv.DictReader(inp):
            t, n, p, m = (r[k] for k in ('target','name','source','source_name'))
            assert spec[t]['context']==['context begin interpretation Arch .']
            assert lib[p]['arch'] if p in lib else spec[p]['context']==spec[t]['context']
            original = sel[t]['aux']
            provider = (sel if p in sel else lib)[p]['aux']
            i,j = block(original,n)
            a,b = block(provider,m)
            local = original[i:j].strip()
            source = provider[a:b].strip()
            assert 'lemma '+n+':' in local
            # All seven proofs start with proof, by, or apply.
            statement, proof = re.split(r'\s+(?=(?:proof|by|apply)\b)',local,maxsplit=1)
            extra = {'d121_prev_less':'[OF clear pq k]', 'delta_bitmapQ':'[OF sr v]'}.get(n,'')
            used = statement+'\n  by (fact '+m+extra+')'
            if n=='d121_prev_less':
                # The initial "fact" attempt is retained as a separate test.
                (dest/(n+'.fact')).write_text(used+'\n')
                fixed = '[where p=p and q=q and h=h and x=x and v=v, OF clear pq k]'
                for suffix, method, attrs in [('fact_fixed','fact',fixed),('rule','rule',extra)]:
                    (dest/(n+'.'+suffix)).write_text(statement+'\n  by ('+method+' '+m+attrs+')\n')
                used = statement+'\n  by (rule '+m+fixed+')'
            (dest/(n+'.src')).write_text(source+'\n')
            (dest/(n+'.local')).write_text(local+'\n')
            (dest/(n+'.use')).write_text(used+'\n')
            tests.append(dict(t=t,n=n,m=m))
    write(dest/'tests.json',tests)


def run():
    folder = Path('state/probe')
    out = Path('/results')
    data = []
    service = sp.Popen(['./pm','probe-server'])
    try:
        for _ in range(180):
            if service.poll() is not None:
                raise RuntimeError('Probe service failed')
            log = folder/'server.log'
            if log.exists() and b'PROBE_READY' in log.read_bytes():
                break
            time.sleep(1)
        else:
            raise TimeoutError('Probe startup')
        for case in read(Path('/inputs/tests.json')):
            t,n,m = case['t'],case['n'],case['m']
            modes = ['negative','preload','local','use','use','local','local','use']
            if n=='d121_prev_less':
                modes += ['fact','fact_fixed','rule']
            for i,mode in enumerate(modes):
                cmd = ['./pm','probe','--raw', '--no-step-cache','--purpose','helper']
                if mode!='negative':
                    cmd.extend(['--prefix','/inputs/'+n+'.src'])
                cmd += [t,'/inputs/'+n+('.'+mode if mode in ('local','fact','fact_fixed','rule') else '.use')]
                test = sp.run(cmd,text=True,stdout=sp.PIPE,stderr=sp.STDOUT,timeout=90)
                report = json.loads((folder/'probes.jsonl').read_text().splitlines()[-1])
                assert report['argv'][1:]==cmd[2:]
                diagnostic = folder/report['run']/'diagnostic.log'
                item = dict(target=t,name=n,source=m,mode=mode,order=i,exit=test.returncode,
                            diagnostic_sha256=sha(diagnostic),**{k:report[k] for k in
                            ['run','request_hash','context_hash','status','seconds','resumed_segments','step_cache']})
                data.append(item)
                print(n,mode,item['status'],round(item['seconds'],3),item['resumed_segments'],flush=True)
                if mode not in ('negative','fact','fact_fixed','rule') and report['status']!='finished':
                    print(test.stdout[-800:],flush=True)
                (out/(n+'-'+str(i)+'.log')).write_bytes(diagnostic.read_bytes())
                write(out/'probe.json',data)
    finally:
        (folder/'stop').touch()
        service.wait(timeout=45)


def main():
    out = Path(sys.argv[1]).resolve()
    out.mkdir(parents=True)
    dest,mounts,image,_ = prepare(out,['c0121','c0167','c0180'])
    materialize(dest)
    results = out/'results'
    results.mkdir()
    cmd = ['docker','run','--rm','--network','none','--cpus','3','--memory','12g',
           '--memory-swap','12g','--pids-limit','1024','-e','PM_NATIVE_SLOTS=1','-e','PM_IMAGE_DIGEST='+image]
    for path in ['/workspace/verification/isabelle','/sel4-project/verification/l4v','/semantic-base','/parent-heaps']:
        cmd += ['-v',str(Path(mounts[path]).resolve(strict=True))+':'+path+':ro']
    cmd += ['-v',str(dest)+':/inputs:ro','-v',str(results)+':/results','-v',str(HERE)+':/src:ro']
    setup = """set -eu
cp -r /inputs/work /work
cp -r /inputs/task /task
mkdir -p /run/native-gate /agent-home/.isabelle/etc
python3 -I -B /task/capacity.py >/run/native-gate/capacity
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_AGENT=replay PM_ATTEMPT=localprobe
cd /work
python3 -B /src/probe_local.py --inside"""
    sp.run(cmd+[image,'bash','-c',setup],check=True)


if __name__=='__main__':
    run() if sys.argv[1:]==['--inside'] else main()

