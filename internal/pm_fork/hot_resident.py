"""Materialize one v5 PM_Warm from a disposable branch and import it offline.

Only import from a verified internal pack. The serving process still checks the
heap against its *live* parent and inspects pinned theories in Isabelle/ML.
"""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

if __name__ == '__main__':
    sys.path.insert(0, '/work')
    import native
else:
    from regen.v5.work import native

HOME = Path('work/state/refine')
ROOT = b'session PM_Warm = Semantic_Base +\n'


def _file(path):
    native.require(path.is_file() and path.resolve() == path.absolute(),
                   f'Unsafe or missing Resident input: {path}')
    return path


def _read(path):
    return json.loads(_file(path).read_bytes())


def _plan(stage, cp, *, historical=False):
    """Render exactly the closure that prewarm/load.py will request."""
    bench = stage/'task/benchmark.json'
    index = stage/'parent-log/cutoff/selected.json' if historical else stage/HOME/'selected.json'
    native.require(native.sha_file(_file(bench)) == cp['benchmark_sha256'] and
                   native.sha_file(_file(index)) == cp['selected_sha256'], 'Changed Resident inputs')
    selected = _read(index)
    native.require(len(selected) == cp['verified_targets'] and selected, 'Missing verified targets')
    recorded = cp.get('internal_resident')
    roots = sorted(selected) if recorded is None else recorded['ids']
    native.require(roots == sorted(set(roots)) and set(roots) <= selected.keys(),
                   'Invalid Resident targets')
    inputs = {key: selected[key] for key in roots}
    # Use the same renderer on both sides, without initializing /work state on the host.
    inv = native.Inventory.__new__(native.Inventory)
    inv.scope = 'refine'
    inv.spec = _read(bench)
    inv.by_id = {x['id']: x for x in inv.spec['contracts']}
    native.require(len(inv.by_id) == len(inv.spec['contracts']) and
                   all(re.fullmatch('c[0-9]{4,}', k) for k in inv.by_id), 'Invalid contract IDs')
    files, order = inv.sources(inputs, roots)
    versions = native.routing.versions(order, inputs)
    selection_hash = native.tr.fingerprint(versions)
    if recorded is not None:
        libs = {name for entry in inputs.values() for name in native.libraries(entry)}
        native.require(selection_hash == recorded['selection_hash'] and len(libs) == recorded['libraries'],
                       'Changed recorded Resident closure')
    return dict(benchmark_id=inv.spec['benchmark_id'], roots=roots, ids=order, inputs=inputs,
                files=native.file_hashes(files), selection_hash=selection_hash)


def _parent(stage, cp):
    """Reproduce native.parent_identity from the branch's archived environment."""
    manifest = _read(stage/'parent-log/environment-manifest.json')
    native.require(manifest['image_digest'] == cp['image_digest'], 'Changed Resident runtime')
    files = manifest['files']
    heaps = {Path(k): v for k, v in files.items() if k.startswith('/parent-heaps/')}
    platform, = [p.parent.name for p in heaps if p.name == 'Semantic_Base']
    parent = Path('/parent-heaps') / platform
    identity = native.tr.fingerprint([
        cp['image_digest'], files['/workspace/verification/isabelle/bin/isabelle'],
        {p.name: h for p, h in heaps.items() if p.parent == parent and not p.suffix}])
    return platform, identity


def _copy(src, dst, cp, plan, run, platform, parent):
    """Allowlist run files and verify the copied bytes before publication."""
    native.require(re.fullmatch('[a-f0-9]{32}', run) and re.fullmatch('[A-Za-z0-9_-][A-Za-z0-9._-]*', platform),
                   'Invalid Resident heap path')
    image = Path('heap')/platform/'PM_Warm'
    names = ['manifest.json', 'result.json']
    for rel in [*names, 'heap/ROOT', *('repo/' + k for k in plan['files']), image]:
        (dst/rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_file(src/rel), dst/rel)
    result = _read(dst/'result.json')
    manifest = _read(dst/'manifest.json')
    expected = dict(run=run, operation='checkpoint', status='passed', returncode=0,
                    benchmark_id=plan['benchmark_id'], roots=plan['roots'], ids=plan['ids'],
                    source_sha256=native.digest(native.encode(plan['files'])), parent_identity=parent)
    native.require(all(result.get(k) == v for k, v in expected.items())
                   and manifest['inputs'] == plan['inputs'] and manifest['files'] == plan['files']
                   and all(native.sha_file(dst/'repo'/k) == v for k, v in plan['files'].items()),
                   'Unverified Resident checkpoint or mismatched source closure')
    path = dst/image
    path.chmod(0o444)
    native.require((dst/'heap/ROOT').read_bytes() == ROOT and
                   0 < path.stat().st_size == result['heap_bytes'] and
                   native.sha_file(path) == result['heap_sha256'], 'Resident heap mismatch')
    return dict(snapshot=cp['internal_snapshot'], benchmark_sha256=cp['benchmark_sha256'],
                selected_sha256=cp['selected_sha256'], image_digest=cp['image_digest'],
                run=run, platform=platform, sha256=result['heap_sha256'],
                targets=len(plan['roots']), selection_hash=plan['selection_hash'], compatible=True,
                metadata={name: native.sha_file(dst/name) for name in names})


def build(output):
    """Run inside the disposable, network-isolated v5 environment."""
    cp = _read(Path('/log/resume.json'))
    plan = _plan(Path('/'), cp)
    output.mkdir(parents=True, exist_ok=True)
    native.require(output.is_absolute() and output.resolve() == output and not any(output.iterdir()),
                   'Expected an empty private output directory')
    proc = subprocess.run(['/work/pm', 'checkpoint', '--expected-reuse', str(cp['heap_policy']['min_reuse']),
                           '--timeout', '9000', *plan['roots']], cwd='/work',
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
    if proc.returncode:
        raise RuntimeError(f'Resident checkpoint failed ({proc.returncode}): {proc.stdout[-2000:]}')
    run = proc.stdout.split()[0]
    info = _copy(Path('/')/HOME/'runs'/run, output/'run', cp, plan, run,
                 native.platform_id(), native.parent_identity())
    native.atomic(output/'info.json', info)
    return info


def capacity(stage, cp, size=1):
    # A caller can check for a free slot before paying for the isolated build.
    # Never evict an archived run in the restored branch.
    limits = cp['heap_policy']
    existing = list((stage/HOME/'runs').glob('*/heap/*/PM_Warm'))
    required = sum(p.stat().st_size for p in existing) + size
    native.require(len(existing) < limits['max_count'] and required <= limits['max_gib'] * 2**30,
                   'Insufficient Resident heap quota')


def import_cache(stage: Path, cache: Path, cp: dict) -> dict:
    """Install a verified, private run. The caller persists cp after all imports."""
    info = _read(cache/'info.json')
    run = info['run']
    runs = stage/HOME/'runs'
    native.require(runs.resolve() == runs.absolute() and runs.is_dir(), 'Unsafe Resident runs directory')
    plan = _plan(stage, cp)
    platform, parent = _parent(stage, cp)
    capacity(stage, cp, _file(cache/'run/heap'/platform/'PM_Warm').stat().st_size)
    with tempfile.TemporaryDirectory(dir=runs) as temp:
        pending = Path(temp)/'run'
        verified = _copy(cache/'run', pending, cp, plan, run, platform, parent)
        native.require(verified == info, 'Resident cache binding mismatch')
        destination = runs/run
        native.require(not destination.exists() and not destination.is_symlink(), 'Resident run already exists')
        pending.rename(destination)
    recovery = cp.setdefault('recovery', {})
    recovery.setdefault('heaps', {})[run] = info['metadata']
    recovery.setdefault('objects', {})[run] = dict(platform=platform, sha256=info['sha256'])
    if 'internal_resident' in cp:
        cp['internal_resident']['checkpoint'] = run
    return info


if __name__ == '__main__':
    print(json.dumps(build(Path(sys.argv[1]))))
