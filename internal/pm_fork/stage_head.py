"""Prepare only. Preserve the frozen pm-cost benchmark, launcher and all non-planning inputs."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from regen.v5.theory_plan import plan, write_groups
from .spec_graph import build
from .planning import check_slots

REFERENCE = Path('reports/proofmason-refine-cost-a6-auto-8h-20261229-001')
PIN = 'ce461b2319ae586850958161a57b82da6aff17473efc9c3d809d1961050ddf08'
ENV_PIN = '38e5470d8df9fa238d0ea46f7fabcc2778766fabdf6ca29cc7d502d7933de8b7'
PLANNING = {'task/theory-plan.json','task/head-order.json','task/PROMPT.md',
            'work/board.py','work/head_order.py','work/theory_graph.py'}
HERE = Path(__file__).resolve().parent


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check(path, expected):
    if path.is_symlink() or sha(path)!=expected:
        raise ValueError(f'Frozen input mismatch: {path}')


def baseline(ref):
    check(ref/'protocol.json',PIN)
    check(ref/'log/environment-manifest.json',ENV_PIN)
    check_slots(read(ref/'log/environment-manifest.json')['config'])
    p = read(ref/'protocol.json')
    for name,key in [('manifest.json','stage_sha256'),('launch.py','launcher_sha256'),
                     ('analysis/manifest.json','analysis_sha256')]:
        check(ref/name,p[key])
    return p


def budget(p, seconds):
    if seconds is not None:
        if type(seconds) is not int or not 0 < seconds <= p['seconds']:
            raise ValueError('Expected a positive budget within the frozen campaign duration')
        p['seconds'] = seconds
        p['config']['CAMPAIGN_SECONDS'] = str(seconds)


def differences(ref, candidate, *, seconds=None):
    p, q = baseline(ref), read(candidate/'protocol.json')
    budget(p, seconds)
    changes = [k for k in p.keys()|q.keys() if p.get(k)!=q.get(k) and k not in
               ('run_id','stage_sha256','launcher_sha256','planning','reference','working_tree')]
    files, new = [read(d/'manifest.json') for d in (ref,candidate)]
    changes += [k for k in files.keys()|new.keys() if k not in PLANNING and files.get(k)!=new.get(k)]
    changes += ['config.'+k for k in p['config'].keys()|q['config'].keys()
                if p['config'].get(k)!=q['config'].get(k)]
    for sub in (() if (candidate/'log/start.json').exists() else ('task','work','tooling')):
        for f in (candidate/sub).rglob('*'):
            if 'state' in f.relative_to(candidate).parts or '__pycache__' in f.parts:
                continue
            if f.is_file() and str(f.relative_to(candidate)) not in new:
                changes.append('unlisted:'+str(f.relative_to(candidate)))
    for f,h in new.items():
        check(candidate/f,h)
    check(candidate/'manifest.json',q['stage_sha256'])
    check(candidate/'launch.py',q['launcher_sha256'])
    if (candidate/'log/environment-manifest.json').is_file():
        x,y = [read(d/'log/environment-manifest.json') for d in (ref,candidate)]
        x['config']['budget_seconds'] = p['seconds']
        for key in ('limits','machine','cpu_affinity','toolchain','image_digest'):
            if x[key]!=y[key]:
                changes.append(key)
        changes += ['runtime.'+k for k in x['config'].keys()|y['config'].keys()
                    if x['config'].get(k)!=y['config'].get(k)]
    return sorted(changes)


def copy_manifest(src,dst,manifest):
    for name,h in read(manifest).items():
        check(src/name,h)
        (dst/name).parent.mkdir(exist_ok=True,parents=True)
        shutil.copy2(src/name,dst/name)


def launcher(ref, protocol):
    """Verify locked values before credentials are copied, then check actual cgroup before launch."""
    env = read(ref/'log/environment-manifest.json')
    original = (ref/'launch.py').read_text()
    guard = f"""
if __debug__ is False or {{k:v for k,v in p.items() if k!='launcher_sha256'}} != {protocol!r}:
    raise ValueError('Planning run protocol changed')
if sha(Path(__file__)) != p['launcher_sha256']:
    raise ValueError('Launcher changed')
if sha(Path(p['mounts']['/runtime'])/'codex') != {env['files']['/runtime/codex']!r}:
    raise ValueError('Model runtime changed')
if sha(run/'manifest.json')!=p['stage_sha256']:
    raise ValueError('Stage manifest mismatch')
listed = read(run/'manifest.json')
for name,expected in listed.items():
    if sha(run/name)!=expected:
        raise ValueError(f'Frozen file mismatch: {{name}}')
for top in ('work','task','tooling'):
    for item in (run/top).rglob('*'):
        if item.is_symlink() or (item.is_file() and str(item.relative_to(run)) not in listed):
            raise ValueError(f'Unexpected staged file {{item}}')
"""
    probe = f"""from pathlib import Path
import runpy,os
if sorted(os.sched_getaffinity(0)) != sorted({env['cpu_affinity']!r}):
    raise SystemExit('CPU affinity mismatch')
limits = {env['limits']!r}
for key,value in limits.items():
    if (Path('/sys/fs/cgroup')/key).read_text().strip()!=value:
        raise SystemExit('cgroup mismatch: '+key)
resolve = runpy.run_path('/task/capacity.py')['resolve']
if resolve(os.environ['PM_NATIVE_SLOTS'])!={env['config']['resources']!r}:
    raise SystemExit('Effective resource or Isabelle slot mismatch')
"""
    command = "set -e\npython3 -I -B - <<'CHECK'\n"+probe+"CHECK\nexec bash /task/launch.sh"
    anchor = "p=read(run/'protocol.json')\n"
    old = "p['image'],'bash','/task/launch.sh'"
    if original.count(anchor)!=1 or original.count(old)!=1:
        raise ValueError('Launcher layout changed')
    return original.replace(anchor,anchor+guard).replace(old,"p['image'],'bash','-c',"+repr(command))


POLICIES = ('E','E_late_local','E_feedback','E_feedback_explore','E_feedback_demand',
            'E_feedback_response','E_feedback_p0','E_feedback_p0_runtime','E_feedback_open')


def stage(ref, output, policy, *, seconds=None):
    if policy not in POLICIES:
        raise ValueError(policy)
    p = baseline(ref)
    budget(p, seconds)
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(exist_ok=True,parents=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        root = Path(tmp)/'stage'
        copy_manifest(ref,root,ref/'manifest.json')
        copy_manifest(ref/'analysis/src',root/'analysis/src',ref/'analysis/manifest.json')
        shutil.copy2(ref/'analysis/manifest.json',root/'analysis/manifest.json')
        (root/'log').mkdir()
        (root/'work/state/probe').mkdir(parents=True)
        task = root/'task'
        benchmark = read(task/'benchmark.json')
        graph = build(Path(p['mounts']['/sel4-project/verification/l4v'])/'spec',benchmark['contracts'])
        proposal = plan(benchmark,max_size=4,min_similarity=.25)
        write_groups(task,json.dumps(proposal,sort_keys=True).encode())
        settings = dict(policy='E' if policy.startswith('E_feedback') else policy,
                        rotate='requested' if policy.startswith('E_feedback') else False,
                        external=graph['external'],layers=graph['layers'])
        if policy in ('E_feedback_demand','E_feedback_p0','E_feedback_p0_runtime'):
            settings.update(demand=True)
        if policy=='E_feedback_p0_runtime':
            settings.update(static_tie=False)
        if policy in ('E_feedback_response','E_feedback_p0','E_feedback_p0_runtime'):
            settings.update(respond=True)
        if policy=='E_feedback_open':
            settings.update(demand=True,respond=True,static_tie=False,opening=True)
        if policy=='E_feedback_explore' or settings.get('respond'):
            settings.update(exploration='spaced5',explore_after=3,
                            statement_lengths={c['id']:len(c['statement']) for c in benchmark['contracts']})
        (task/'head-order.json').write_text(json.dumps(settings,sort_keys=True))
        with (task/'PROMPT.md').open('a') as prompt:
            prompt.write("""
Use ./pm handoff NAME initially and ./pm brief NAME after batches.
Prefer complete for completion. Consider explore to discover dependencies.
These priorities are advisory. Report real dependencies via ./pm need.
""")
            if settings.get('opening'):
                prompt.write('''
Plan small waves. Each owner starts with plan_info.batch from handoff and takes
the next wave from brief once per submitted batch. Read those statements together.
Launch a first independent --auto --partial batch promptly. Bundle 3-6 plausible
candidates when available. Prefer one compact reusable proof pattern for siblings.
For routine goals send a sound candidate straight to formal checking. Reserve probes
for uncertain steps. Keep generating the next wave while it runs. On a hard blocker
record a real need and continue with the others. Revisit failed steps with diagnostics.
Avoid repeated board refreshes and full task dumps. Preserve all tracking rules.
''')
            elif settings.get('demand'):
                prompt.write('last_need counts consumers missing just this declared provider. downstream includes indirect demand. static_hint is speculative only.\n')
            if settings.get('respond') and not settings.get('opening'):
                prompt.write('''At batch boundaries, include complete if feasible, preserving useful ongoing work.
When blocked, use need for a real missing provider or assist for a specific subgoal.
Use targeted probes or submissions as usual. Repeated alternative work rotates advice
automatically. No acknowledgement or extra polling needed. Explore when useful.
''')
            if policy=='E_feedback_explore':
                prompt.write('''
When the checker is busy or completion is blocked, inspect the explore target.
For a consumer, check one suspected dependency. For a long statement, isolate
one proof obligation. For a provider, test a reusable step. Use a targeted Probe
when useful. Record a confirmed dependency with need or a precise subgoal with
assist. missing_hint contains static guesses only. Never import them blindly.
''')
        for name in ('head_order.py','theory_graph.py'):
            shutil.copy2(HERE.parents[1]/'regen/v5/work'/name,root/'work'/name)
        subprocess.run(['patch','--batch','--fuzz=0','board.py','-i',str(HERE/'head_planning.patch')],
                       cwd=root/'work',check=True)
        files = {str(f.relative_to(root)):sha(f) for d in ('task','work','tooling')
                 for f in sorted((root/d).rglob('*')) if f.is_file()}
        (root/'manifest.json').write_text(json.dumps(files,indent=2))
        p.pop('launcher_sha256')
        p.update(run_id=output.name,planning=policy,reference=p['run_id'],working_tree=True,
                 stage_sha256=sha(root/'manifest.json'))
        (root/'launch.py').write_text(launcher(ref,p))
        p['launcher_sha256']=sha(root/'launch.py')
        (root/'protocol.json').write_text(json.dumps(p,indent=2))
        changes = differences(ref,root,seconds=seconds)
        if changes:
            raise ValueError(changes)
        root.rename(output)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    parser.add_argument('policy',choices=[*POLICIES,'audit'])
    parser.add_argument('--ref',type=Path,default=REFERENCE)
    parser.add_argument('--seconds',type=int,help='Explicit short-test budget, also required during audit')
    args = parser.parse_args()
    if args.policy=='audit':
        changes = differences(args.ref,args.output,seconds=args.seconds)
        print(json.dumps(changes))
        raise SystemExit(bool(changes))
    stage(args.ref,args.output,args.policy,seconds=args.seconds)
