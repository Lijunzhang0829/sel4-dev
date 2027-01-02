"""Stage a fresh machine-C trial without importing previous answers or sessions."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

import market

HERE = Path(__file__).resolve().parent
LAB = Path.home()/'pm-lab'
SOURCE = LAB/'runs/sekvm-basic-s6-c4-12h-20270101-001'
NAMES = dict(alpha='AlphaProof Code-inspired', hunt='Agent Hunt-style v2',
             single='Single Codex', multi='Multi Codex')


def copy(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)


def overlay(key, task, prompt, dest):
    files = {g['id']:g['file'] for g in json.loads(task)['contracts']}
    if len(files) != 851:
        raise ValueError('unexpected task count')
    cfg = dict(method=key, files=files, targets=list(files), seconds=43200,
               benchmark=hashlib.sha256(task).hexdigest())
    if key == 'alpha':
        cfg.update(roles=dict(root='orchestrator', architect='architect', integrator='integrator',
                              lead1='lead', lead2='lead', w1='worker', w2='worker'))
    else:
        cfg.update(roles={f'h{i}':'hunter' for i in range(1,8)}, wallet=1000,
                   prices=market.prices(json.loads(task)['contracts']), policy='syntax-rank-v2')
    copy(HERE/'coord.py',dest/'coord.py')
    copy(HERE/'market.py',dest/'market.py')
    copy(HERE/(key+'.md'),dest/'METHOD.md')
    (dest/'method.json').write_text(json.dumps(cfg,indent=2))
    prompt = f"""Run {NAMES[key]} on 851 fixed SeKVM goals in 12 hours. Maximize verified coverage.
Read /method/METHOD.md first and follow it. Your ID is {next(iter(cfg['roles']))}.
Only the main spawns the other six participants as persistent direct children at the same model and effort.
Roster {cfg['roles']}. Give each its ID, role, rules and deadline. Keep identities stable.
Use python3 /method/coord.py ACTOR OP ARGS for all coordination operations.
Never call ./pm accept directly. Use commit only via the coordinator.
Check the latest selection before committing. Recheck stale batches against it.
For Alpha, return all stale IDs to their writer for resubmission.
Use ./pm check-batch FILE --partial for partial successes. A batch can map IDs to
objects with proof, imports and aux fields. At most one Lemma pm_name per aux.
No custom scripts or automated proof search. Keep working until all targets are
selected, the deadline is reached or genuinely blocked. Report progress.
""" + prompt.split('\n',1)[1].replace('./pm accept RECEIPT, ', '')
    (dest/'PROMPT.md').write_text(prompt)
    return prompt


def stage(key, name, cpu):
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]+', name):
        raise ValueError('invalid trial name')
    src=SOURCE if key!='single' else SOURCE.with_name(SOURCE.name.replace('-s6-', '-single-'))
    subprocess.run(['sha256sum','--quiet','-c','log/binding'],cwd=src,check=True)
    r=LAB/'runs'/name
    r.mkdir(mode=0o700)
    for folder in ('log','home/.codex','work/files','net'):
        (r/folder).mkdir(parents=True)
    (r/'runtime').symlink_to((src/'runtime').resolve())
    (r/'work/pm').symlink_to('/basic/pm')
    for path in ['relay.py','net/connect.py']:
        copy(src/path,r/path)
    for path in ['full-build','run']:
        copy(HERE/path,r/path)
    sandbox=(src/'sandbox').read_text().replace('0-7 bwrap',cpu+' bwrap')
    launch=(src/'launch.py').read_text().replace('0-7',cpu).replace('Codex + Basic fixed',NAMES[key]+' + Basic fixed')
    prompt=(src/'prompt').read_text().replace('Reserve time for final ./pm build, repair and status.', 'Report final status.').replace('before final build','before exit')
    prompt+='\nNo global builds during generation. The supervisor runs pm build --full on the exported selection after exit.\n'
    if key in ('alpha','hunt'):
        task=(LAB/'assets/sekvm/dataset/task/benchmark.json').read_bytes()
        prompt=overlay(key,task,prompt,r/'method')
        sandbox=sandbox.replace('--chdir /work','--ro-bind "$PWD/method" /method --ro-bind "$PWD/protocol.json" /protocol.json --chdir /work')
    (r/'prompt').write_text(prompt)
    (r/'launch.py').write_text(launch)
    (r/'sandbox').write_text(sandbox)
    (r/'sandbox').chmod(0o700)
    paths=[p for p in sorted(r.rglob('*')) if p.is_file() and not p.is_symlink()]
    entries=[line for line in (src/'log/binding').read_text().splitlines()
             if line.split()[-1].startswith(('../coq/basic/','../../assets/','runtime/'))]
    entries.extend(f'{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(r)}' for p in paths)
    (r/'log/binding').write_text('\n'.join(entries)+'\n')
    subprocess.run(['sha256sum','--quiet','-c','log/binding'],cwd=r,check=True)
    print(r)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('method',choices=NAMES)
    parser.add_argument('name')
    parser.add_argument('--cpu',choices=['0-7','8-15','12-19'],default='0-7')
    a=parser.parse_args()
    stage(a.method,a.name,a.cpu)
