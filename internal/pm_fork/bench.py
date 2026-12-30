"""Compare trusted Python drivers on one read-only checkpoint with different engines."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from .store import digest, require
from regen.v5.__main__ import prepare
from regen.v5.tooling.vero.isabelle.campaign_log import sha


def run(stage, driver, data, *, current=False):
    """The driver receives identical files and historical timestamps, not a wall-clock simulation."""
    stage = stage.resolve()
    cp = json.loads((stage/'log/resume.json').read_bytes())
    require(not (stage/'log/status.json').exists(), 'Use an unstarted branch')
    for name in ('board','selected'):
        require(sha(stage/'work/state/refine'/f'{name}.json') == cp[name+'_sha256'], 'State changed')
    require(sha(stage/'task/benchmark.json')==cp['benchmark_sha256'], 'Changed benchmark')
    require(all((stage/p).resolve()==stage/p and sha(stage/p)==v for p,v in cp['tools'].items()),
            'Modified branch tools. Use --current to test workspace changes')
    task = stage/'task' if cp.get('internal_planning') else data/'task'
    with tempfile.TemporaryDirectory() as tmp:
        src = stage
        if current:
            src = Path(tmp)/'engine'
            prepare(stage/'task/benchmark.json',src)
        require(os.getuid() and os.getgid(), 'Run as the campaign owner')
        cmd = ['docker','run','--rm','--pull=never','--network=none','--read-only',
               '--cap-drop=ALL','--security-opt=no-new-privileges','--user',f'{os.getuid()}:{os.getgid()}',
               '--cpus=1','--memory=1g','--pids-limit=64','--workdir=/work','--entrypoint=python3']
        for path, dest in [(src/'work','/work'), (data/'work/state','/work/state'),
                           (task,'/task'), (data/'semantic.json','/semantic.json'),
                           (driver.resolve(),'/driver.py')]:
            require(path.exists() and ':' not in str(path), 'Missing or invalid input')
            cmd += ['-v',f'{path}:{dest}:ro']
        code = {p.name:sha(p) for p in (src/'work').iterdir() if p.is_file()}
        start = time.monotonic()
        output = subprocess.check_output(cmd+[cp['image_digest'],'-I','-B','/driver.py'],timeout=120)
        return dict(snapshot=cp['internal_snapshot'],driver=sha(driver),engine=code,
                    seconds=round(time.monotonic()-start,3),observations=json.loads(output))


def compare(pair, driver, current=False):
    pair = pair.resolve()
    description = json.loads((pair/'pair.json').read_bytes())
    left, right = [pair/arm['branch'] for arm in description['branches']]
    require(left.parent==right.parent==pair and not left.is_symlink() and not right.is_symlink(),
            'Invalid pair layout')
    # Mount the same baseline data even when comparing two engine directories.
    # The shipped driver only reads state, task/benchmark.json and semantic.json.
    require(sha(left/'semantic.json')==sha(right/'semantic.json'), 'Mismatched semantic contexts')
    if description.get('planning_changes'):
        from . import planning
        require(not current, 'Use a fresh planning pair for changed code')
        checkpoints = [json.loads((arm/'log/resume.json').read_bytes()) for arm in (left, right)]
        planning.compare(*checkpoints)
        for arm, cp in zip((left,right), checkpoints):
            planning.verify(arm,cp)
    a = run(left,driver,left)
    b = run(right,driver,left,current=current)
    require(a['snapshot']==b['snapshot']==description['snapshot'] and a['driver']==b['driver'],
            'Mismatched branches or driver')
    changed = sorted(k for k in a['engine'].keys() | b['engine'].keys() if a['engine'].get(k)!=b['engine'].get(k))
    for side in (a,b):
        side['engine'] = digest(json.dumps(side['engine'],sort_keys=True).encode())
    return dict(changed_work_files=changed,same_output=a['observations']==b['observations'],
                baseline=a,candidate=b)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('pair',type=Path)
    cli.add_argument('--driver',type=Path,default=Path(__file__).with_name('routing_driver.py'))
    cli.add_argument('--current',action='store_true',help='Prepare fresh work tools from this checkout')
    print(json.dumps(compare(**vars(cli.parse_args())),indent=2))


if __name__=='__main__':
    main()
