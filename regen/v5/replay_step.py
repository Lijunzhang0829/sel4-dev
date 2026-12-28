"""Replay archived check-batch inputs under the original image, without any model credentials."""
import argparse
import json
import os
import time
from pathlib import Path
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent


def prepare(run, dest, prefixes):
    dest.mkdir(parents=True)
    shutil.copyfile(run / 'task/benchmark.json', dest / 'benchmark.json')
    expected = []
    for i, prefix in enumerate(prefixes):
        if not prefix.isalnum():
            raise ValueError(prefix)
        folder, = (run/'work/state/refine/runs').glob(prefix+'*')
        row = json.loads((folder/'result.json').read_bytes())
        inputs = json.loads((folder/'manifest.json').read_bytes())['inputs']
        submission = json.loads((folder/'submission.json').read_bytes())
        if folder.name != row['run'] or row['operation'] != 'check-batch':
            raise ValueError('Unexpected run')
        providers = {k:v for k,v in inputs.items() if k not in submission}
        if i and providers != common:
            raise ValueError('Provider versions changed')
        common = providers
        (dest/f'{i}.json').write_text(json.dumps(submission))
        expected.append({k:row[k] for k in ('run','source_sha256','status','allow_partial','seconds')})
    (dest/'selected.json').write_text(json.dumps(common))
    (dest/'expected.json').write_text(json.dumps(expected))


def managed(home, expected, providers, sample):
    env = dict(os.environ, PM_AGENT='checker-manager',
               PM_MANAGER_UNTIL=str(time.monotonic()+3600))
    proc = subprocess.Popen([sys.executable,'manager.py'],env=env)
    try:
        time.sleep(1)
        for i,old in enumerate(expected):
            args = ['./pm','submit',f'/inputs/{i}.json','--auto','--timeout','600']
            if old['allow_partial']:
                args.append('--partial')
            token = subprocess.check_output(args,text=True).strip()
            deadline = time.monotonic()+750
            while time.monotonic() < deadline:
                assert proc.poll() is None
                subprocess.run(['./pm','worker','--once'],check=True,stdout=subprocess.DEVNULL)
                job = json.loads((home/'jobs'/(token+'.json')).read_bytes())
                if job['state'] not in ('running','queued'):
                    break
                time.sleep(max(1,job.get('retry_at',0)-time.time()))
            else:
                raise TimeoutError('Managed replay stalled')
            row = json.loads((home/'runs'/job['run']/'result.json').read_bytes())
            print('managed',old['run'],row['status'],row['seconds'],job['attempts'],
                  job.get('admission_waits',0),row['loaded'],flush=True)
            sample('managed')
            assert row.get('service') and job['attempts']==1
            assert row['source_sha256']==old['source_sha256'] and row['status']==old['status']
            assert not set(row['loaded']).intersection(providers)
    finally:
        service = home/'service.json'
        if service.exists():
            (Path(json.loads(service.read_bytes())['path'])/'stop').touch()
            for _ in range(100):
                if not service.exists():
                    break
                time.sleep(.1)
        proc.terminate()
        proc.wait(timeout=10)


def inside():
    home = Path('state/refine')
    call = ['./pm']
    subprocess.run(call+['status'], check=True, stdout=subprocess.DEVNULL)
    shutil.copyfile('/inputs/selected.json',home/'selected.json')
    expected = json.loads(Path('/inputs/expected.json').read_bytes())
    providers = json.loads((home/'selected.json').read_bytes())
    def sample(label):
        cg = Path('/sys/fs/cgroup')
        stats = {name:(cg/name).read_text().strip() for name in ('memory.current','memory.peak','memory.events')}
        print(label, json.dumps(stats), flush=True)
        if any(int(line.split()[1]) for line in stats['memory.events'].splitlines() if line.startswith('oom')):
            raise RuntimeError('OOM')
    def run(args):
        result = subprocess.run(call+args,stdout=subprocess.PIPE,text=True)
        path = home/'runs'/result.stdout[:32]/'result.json'
        if not path.is_file():
            raise RuntimeError(result.stdout[:200])
        row = json.loads(path.read_bytes())
        print(args[0],row['status'],row['seconds'],len(row['loaded']),row.get('heap_bytes'),flush=True)
        sample(args[0])
        return row
    sample('before')
    # Optional real parallel exploration, isolated from the proof candidates.
    if os.getenv('REPLAY_PROBES'):
        count = int(os.environ['REPLAY_PROBES'])
        for lane in range(1,count+1):
            subprocess.Popen(call+['probe-server','--lane',str(lane)])
        for lane in ['probe']+[f'probe-{n}' for n in range(2,count+1)]:
            for _ in range(90):
                if (Path('state')/lane/'generation').exists():
                    break
                time.sleep(1)
            else:
                raise RuntimeError('Probe did not start')
        probes=[subprocess.Popen(call+['probe'],stdin=subprocess.PIPE,text=True) for _ in range(2)]
        for probe in probes:
            probe.stdin.write('lemma replay_probe: "True" by simp\n')
            probe.stdin.close()
        for probe in probes:
            assert probe.wait(timeout=120)==0
        sample('probes')
    if Path('/saved/result.json').exists():
        snap = json.loads(Path('/saved/result.json').read_bytes())
        assert len(snap['run'])==32 and snap['run'].isalnum()
        shutil.copytree('/saved',home/'runs'/snap['run'])
    else:
        snap = run(['checkpoint','--expected-reuse','3',*sorted(providers)])
    assert snap['status']=='passed'
    if os.getenv('REPLAY_MANAGED'):
        managed(home,expected,providers,sample)
    else:
        explicit(home,call,snap,expected,providers,sample)
    if os.getenv('REPLAY_PROBES'):
        if count==3:
            assert 'probe_release_requested' in Path('state/timeline.jsonl').read_text()
            print('excess probe release confirmed',flush=True)
        for folder in Path('state').glob('probe*'):
            (folder/'stop').touch()
    sample('final')


def explicit(home,call,snap,expected,providers,sample):
    with subprocess.Popen(call+['serve','--checkpoint',snap['run']],stdout=subprocess.PIPE,text=True) as server:
        folder = Path(server.stdout.readline().strip())
        try:
            for _ in range(300):
                if server.poll() is not None:
                    raise RuntimeError('Resident failed')
                diag = folder/'diagnostic.log'
                if diag.exists() and 'RESIDENT_READY' in diag.read_text(errors='replace'):
                    break
                time.sleep(1)
            else:
                raise TimeoutError('No ready marker')
            for i, old in enumerate(expected):
                row = run(['check-batch',f'/inputs/{i}.json','--resident','--timeout','600']+(['--partial'] if old['allow_partial'] else []))
                print('compare',old['run'],row['source_sha256']==old['source_sha256'],old['status'],row['loaded'][:5],flush=True)
                assert row['source_sha256']==old['source_sha256'] and row['status']==old['status']
                assert not set(row['loaded']).intersection(providers)
        finally:
            (folder/'stop').touch()
            try:
                server.wait(timeout=30)
            except subprocess.TimeoutExpired:
                server.kill()


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--slots', default='auto', help='auto or positive process ceiling')
    p.add_argument('--managed',action='store_true')
    p.add_argument('--saved',type=Path,help='trusted local checkpoint directory from this replay')
    p.add_argument('--probes',type=int,choices=[2,3])
    p.add_argument('run',type=Path)
    p.add_argument('dest',type=Path)
    p.add_argument('prefixes',nargs='+')
    args=p.parse_args()
    prepare(args.run,args.dest,args.prefixes)
    old, = json.loads(subprocess.check_output(['docker','inspect',args.run.name]))
    mounts={v['Destination']:v['Source'] for v in old['Mounts']}
    cmd=['docker','run','--rm','--network','none','--memory','34g','--memory-swap','34g','--pids-limit','4096']
    for path in ['/workspace/verification/isabelle','/sel4-project/verification/l4v','/semantic-base','/parent-heaps']:
        cmd+=['-v',mounts[path]+':'+path+':ro']
    cmd+=['-e','PM_NATIVE_SLOTS='+args.slots]
    if args.saved:
        cmd+=['-v',str(args.saved.resolve(strict=True))+':/saved:ro']
    if args.managed:
        cmd+=['-e','REPLAY_MANAGED=1']
    if args.probes:
        cmd+=['-e',f'REPLAY_PROBES={args.probes}']
    cmd+=['-v',str(HERE)+':/src:ro','-v',str(args.dest.resolve())+':/inputs:ro']
    setup="""set -eu
cp -r /src/work /work
cp -r /src/task /task
cp /inputs/benchmark.json /task/
mkdir -p /run/native-gate /agent-home/.isabelle/etc
PM_NATIVE_SLOTS=$(python3 -I -B /task/capacity.py)
echo "$PM_NATIVE_SLOTS" >/run/native-gate/capacity
cat /run/native-gate/resources.json; echo
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_AGENT=replay PM_ATTEMPT=replay PM_NATIVE_SLOTS
cd /work
python3 -B /src/replay_step.py --inside"""
    subprocess.run(cmd+[old['Image'],'bash','-c',setup],check=True)


if __name__=='__main__':
    inside() if sys.argv[1:]==['--inside'] else main()
