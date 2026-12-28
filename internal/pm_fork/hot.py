"""Make reusable Isabelle child heaps from a private, unstarted v5 fork."""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

from regen.v5.tooling.vero.isabelle.campaign_log import sha
from regen.v5.work.pmtrace import fingerprint
from . import hot_resident, launch, probe_image
from .store import digest, encode, require

HERE = Path(__file__).resolve().parent
CHECKERS = ('work/probe.ML', 'work/batch.ML', 'work/resident.ML', 'work/native.py',
            'work/probe-server', 'work/probe', 'task/launch.sh', 'task/prewarm/load.py')


def private(path):
    require(path.resolve() == path and path.is_dir() and
            path.stat().st_uid == os.getuid() and not path.stat().st_mode & 0o077,
            'Use a private directory owned by this user (0700)')


def binding(stage, cp, *, historical=False):
    from . import hot_overlay
    tools = hot_overlay.originals(stage, cp)
    parent_log = stage/'parent-log'
    paths = {'environment-manifest.json': sha(parent_log/'environment-manifest.json'),
             'cutoff/selected.json': cp['selected_sha256']}
    archive = (parent_log/'archive.json').read_bytes()
    require(digest(archive) == cp['previous_archive_sha256'] and
            paths.items() <= json.loads(archive).items(), 'Changed parent archive')
    plan = hot_resident._plan(stage, cp, historical=historical)
    platform, parent = hot_resident._parent(stage, cp)
    require(re.fullmatch(r'[\w-][\w.-]*', platform), 'Unsafe ML platform')
    probes = {}
    for lane, expected in cp['recovery']['probes'].items():
        require(re.fullmatch(r'probe(?:-long|-[1-9][0-9]*)?', lane), 'Invalid Probe lane')
        path = stage/'work/state'/lane/f"prefixes.json.previous.{cp['invocations']}"
        require(path.resolve() == path and sha(path) == expected, 'Changed Probe prefix index')
        old = json.loads(path.read_bytes())['keys']
        require(len(set(old)) == len(old) <= 128 and
                all(re.fullmatch('[a-f0-9]{64}', k) for k in old), 'Invalid Probe keys')
        probes[lane] = dict(keys_sha256=fingerprint(old), count=len(old), platform=platform)
    return dict(schema=1, snapshot=cp['internal_snapshot'], archive=cp['previous_archive_sha256'],
                image=cp['image_digest'], platform=platform, parent=parent,
                benchmark=cp['benchmark_sha256'], selected=cp['selected_sha256'],
                scope='recorded' if 'internal_resident' in cp else 'full',
                targets=len(plan['roots']), selection_hash=plan['selection_hash'], probes=probes,
                tools={k: tools[k] for k in CHECKERS}, adapter=sha(HERE/'probe_image.py'))


def inventory(pack):
    files = {}
    for path in sorted(pack.rglob('*')):
        require(not path.is_symlink() and (path.is_dir() or path.is_file()), 'Unsafe cache entry')
        if path.is_file() and path != pack/'index.json':
            files[str(path.relative_to(pack))] = sha(path)
    return files


def prepare_builder(stage, scratch):
    tools = scratch/'tools'
    tools.mkdir()
    work = scratch/'work'
    shutil.copytree(stage/'work', work, symlinks=True)
    for name in ('hot_build.py', 'hot_resident.py'):
        shutil.copy2(HERE/name, tools/name)
    shutil.copy2(stage/'log/resume.json', tools/'resume.json')
    # A reconstructed leaf may create incidental ancestors. The final hit
    # sweep puts the requested entries first. save_ml trims the same suffix.
    loader = (stage/'task/prewarm/load.py').read_text()
    check = "read(directory/'prefixes.json')['keys']==old"
    require(loader.count(check) == 1, 'Unsupported prefix verification')
    (tools/'load.py').write_text(loader.replace(check, check.replace('==old', '[:len(old)]==old')))
    source = (work/'probe.ML').read_text()
    (tools/'save.ML').write_text(probe_image.save_ml(source))
    server = work/'probe-server'
    text = server.read_text()
    anchor = '-e "$(cat ../../probe.ML)"'
    require(text.count(anchor) == 1, 'Unsupported Probe launcher')
    server.write_text(text.replace(anchor, '-e "$(cat /hot-tools/save.ML)" '
        '-e "ML_Heap.save_child \\"/hot-output/probes/$lane/$PM_HOT_PLATFORM/PM_Probe\\""'))
    launcher = (stage/'task/launch.sh').read_text()
    mark = 'if [[ -f /log/resume.json'
    require(launcher.count(mark) == 1, 'Unsupported campaign launcher')
    (tools/'launch.sh').write_text(launcher.split(mark)[0] +
        'cd /work\nexec runuser -u harnessagent -- python3 -B /hot-tools/hot_build.py\n')
    pack = scratch/'pack'
    pack.mkdir(mode=0o700)
    (pack/'probes').mkdir()
    (pack/'probes/restore.ML').write_text(probe_image.restore_ml(source))
    return pack


def builder_command(command, scratch):
    """Keep the parent's read-only assets and limits. No campaign writable mounts."""
    args = []
    it = iter(command[:-4])
    for flag in it:
        if flag == '--detach':
            args.append('--rm')
        elif flag == '--name':
            next(it)
            args.extend(['--name', 'pm-pack-'+uuid.uuid4().hex])
        elif flag == '--mount':
            mount = next(it)
            if mount.endswith(',readonly'):
                args.extend(['--mount', mount])
        else:
            args.append(flag)
    launch.mount(args, scratch/'work', '/work', writable=True)
    launch.mount(args, scratch/'pack', '/hot-output', writable=True)
    launch.mount(args, scratch/'tools', '/hot-tools')
    require(command[-3:-1] == ['bash','-ec'] and command[-1].endswith('exec bash /task/launch.sh')
            and args[args.index('--network')+1] == 'none', 'Expected isolated offline launcher')
    boot = command[-1].removesuffix('exec bash /task/launch.sh')
    return args + command[-4:-1] + [boot + '''mkdir -p /log /agent-home
cp /hot-tools/resume.json /log/resume.json
exec bash /hot-tools/launch.sh''']


def read_index(pack):
    index = pack/'index.json'
    require(not index.is_symlink() and index.is_file(), 'Missing hot pack index')
    data = index.read_bytes()
    require(digest(data) == pack.name, 'Invalid hot pack SHA-256')
    return json.loads(data)


def packs(root):
    private(root)
    for pack in sorted(root.iterdir()):
        if re.fullmatch('[a-f0-9]{64}', pack.name):
            private(pack)
            yield pack, read_index(pack)


def catalog(root):
    """Report intact disk images separately from the immutable source archive."""
    by_snapshot = {}
    for pack, index in packs(root.resolve()):
        identity = index['binding']
        files = inventory(pack)
        require(files == index['files'], 'Hot pack file digest mismatch')
        data = details(pack, identity, files)
        report = dict(pack=pack.name, scope=identity['scope'], targets=identity['targets'],
                      probes={k:v['count'] for k,v in data['probes'].items()},
                      checker=digest(encode(identity['tools'])),
                      bytes=sum((pack/k).stat().st_size for k in files))
        by_snapshot.setdefault(identity['snapshot'], []).append(report)
    return by_snapshot


def cached(stage, cp, root):
    """Serialize cache misses. The caller always verifies every file before import."""
    root = root.resolve()
    require(not root.is_relative_to(stage) and not stage.is_relative_to(root),
            'Use a separate private cache')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    private(root)
    identity = binding(stage, cp)
    # Opening the directory avoids trusting any lock-file symlink.
    with contextlib.ExitStack() as stack:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        for pack, index in packs(root):
            if index['binding'] == identity:
                return pack, 'hit'
        print('Building new Isabelle images offline', file=sys.stderr, flush=True)
        return Path(build(stage, root)['path']), 'built'


def build(stage, root):
    from .snapshot import inspect
    start = time.monotonic()
    stage = stage.resolve(strict=True)
    root = root.resolve()
    require(not root.is_relative_to(stage) and not stage.is_relative_to(root),
            'Use a separate private cache')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    private(root)
    cp = json.loads((stage/'log/resume.json').read_bytes())
    require('internal_hot' not in cp, 'Use a fresh fork without --hot')
    prior = inspect(cp['previous_container'])
    command, env = launch.plan(stage, cp, prior, cp['container'], prewarm=True)
    hot_resident.capacity(stage, cp)
    subprocess.run([sys.executable, '-B', '-m', 'regen.v5.preflight', str(stage)],
                   check=True, stdout=sys.stderr)
    launch.verify_inputs(stage, cp, prior)
    identity = binding(stage, cp)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        scratch = Path(tmp)
        pack = prepare_builder(stage, scratch)
        subprocess.run(builder_command(command, scratch), env={**os.environ, **env},
                       check=True, stdin=subprocess.DEVNULL, stdout=sys.stderr)
        files = inventory(pack)
        require(identity == binding(stage, cp), 'Changed cache inputs during build')
        index = encode(dict(binding=identity, files=files))
        (pack/'index.json').write_bytes(index)
        target = root/digest(index)
        info = details(pack, identity, files)
        pack.rename(target)
    return dict(path=str(target), seconds=round(time.monotonic()-start, 3),
                targets=info['resident']['targets'], probes=info['probes'])


def details(pack, identity, files):
    meta = json.loads((pack/'resident/info.json').read_bytes())
    platform = identity['platform']
    require(meta['sha256'] == files[f'resident/run/heap/{platform}/PM_Warm'] and
            meta['selection_hash'] == identity['selection_hash'] and
            meta['targets'] == identity['targets'], 'Wrong Resident image')
    probes = {}
    for lane, data in identity['probes'].items():
        name = f'probes/{lane}/{platform}/PM_Probe'
        require((pack/name).stat().st_size and (pack/'probes'/lane/'ROOT').read_bytes()
                == b'session PM_Probe = Semantic_Base +\n', 'Invalid Probe image')
        probes[lane] = dict(data, sha256=files[name])
    return dict(resident=meta, probes=probes)


def verify(stage, cp, pack, *, historical=False):
    """Use the directory name as a pinned digest, never trust paths from the index."""
    pack = pack.absolute()
    require(not stage.is_relative_to(pack) and not pack.is_relative_to(stage),
            'Hot pack must be outside the fork')
    private(pack)
    payload = read_index(pack)
    identity = binding(stage, cp, historical=historical)
    require(payload['binding'] == identity, 'Hot pack snapshot, scope, parent or checker mismatch')
    files = inventory(pack)
    require(files == payload['files'], 'Hot pack file digest mismatch')
    expected = probe_image.restore_ml((stage/'work/probe.ML').read_text()).encode()
    require(files['probes/restore.ML'] == digest(expected), 'Changed Probe adapter')
    return dict(path=str(pack), pack=pack.name, **details(pack, identity, files))


def install(stage, cp, pack):
    from . import hot_overlay
    info = verify(stage, cp, pack)
    resident = hot_resident.import_cache(stage, pack/'resident', cp)
    require(resident == info['resident'], 'Changed Resident cache during import')
    cp['internal_hot'] = info
    hot_overlay.install(stage, cp)
    return info


def attach(stage, cp, command, env):
    info = cp['internal_hot']
    pack = Path(info['path'])
    require(verify(stage, cp, pack) == info, 'Changed hot pack reference')
    resident = info['resident']
    run = stage/hot_resident.HOME/'runs'/resident['run']
    for name, expected in {**resident['metadata'],
                           'heap/'+resident['platform']+'/PM_Warm': resident['sha256']}.items():
        path = run/name
        require(path.resolve() == path and sha(path) == expected, 'Changed staged Resident heap')
    launch.mount(command, pack/'probes', '/pm-images')
    env['PM_HOT_PACK'] = info['pack']


def verified_scope(stage, cp, expected, receipt):
    """Check the actual hot receipt against the pinned images and the vault scope."""
    info = cp['internal_hot']
    require(verify(stage, cp, Path(info['path']), historical=True) == info, 'Changed hot pack')
    resident = info['resident']
    require(receipt['heap'] == resident['run'] and receipt['heap_sha256'] == resident['sha256']
            and receipt['rechecked'] == 0 and receipt['replay'] is None
            and receipt['pinned'] == resident['targets'] == expected['selected']
            and receipt['selection_hash'] == resident['selection_hash'] == expected['selection_hash'],
            'Resident was not loaded from the expected image')
    require(info['probes'].keys() == receipt['probes'].keys(), 'Wrong hot Probe lanes')
    for name, image in info['probes'].items():
        lane = receipt['probes'][name]
        require(lane['heap_sha256'] == image['sha256'] and lane['priming_requests'] == 0
                and lane['passes'] == 1 and lane['keys_sha256'] == image['keys_sha256']
                and lane['count'] == image['count'], 'Probe did not restore from the expected heap')
    return dict(expected, heaps={resident['run']: resident})


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=['build'])
    p.add_argument('stage', type=Path)
    p.add_argument('cache', type=Path)
    args = p.parse_args()
    try:
        print(json.dumps(build(args.stage, args.cache), indent=2))
    except (OSError, ValueError, KeyError) as exc:
        p.error(str(exc))


if __name__ == '__main__':
    main()
