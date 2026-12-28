"""Reversible private branch hooks for loading a verified Resident/Probe pack.

Only apply to the disposable copy of v5. Keep each substitution reversible so
the launcher can bind a pack to the underlying tools even on a subsequent fork.
"""
from pathlib import Path

from .store import digest, require


_PROCESS = ('    isabelle process -d /sel4-project/verification/l4v -d /semantic-base '
            '-l Semantic_Base -o threads=2 -o quick_and_dirty=false -o parallel_proofs=0 '
            '-e "$(cat ../../probe.ML)" >>server.log 2>&1 || code=$?')

# Only the prewarm child receives PM_HOT_RESTORE. Any new live worker, even
# in the same container, continues to start with an empty cache.
_SERVER = r'''    if [[ -n ${PM_HOT_RESTORE-} ]]; then
        [[ ${PM_AGENT-} == reconstruction && -n ${PM_RECOVERY_START-} &&
           ${PM_HOT_PACK-} == "$PM_HOT_RESTORE" ]] || exit 2
        printf 'ISABELLE_HEAPS="%s"\n' "/pm-images/$lane" >>home/.isabelle/etc/settings
        isabelle process -d /sel4-project/verification/l4v -d /semantic-base -d "/pm-images/$lane" -l PM_Probe -o threads=2 -o quick_and_dirty=false -o parallel_proofs=0 -e "$(cat /pm-images/restore.ML)" >>server.log 2>&1 || code=$?
        rm -f generation
        exit "$code"
    fi
''' + _PROCESS

_CHECK_HOT = '''    hot = cp.get('internal_hot')
    if hot is not None:
        check(hot['pack'] and hot['pack']==os.getenv('PM_HOT_PACK'), 'Hot pack binding mismatch')
        check(hot['probes'].keys()==probes.keys(), 'Hot Probe lanes changed')
        for lane, image in hot['probes'].items():
            path = Path('/pm-images')/lane/image['platform']/'PM_Probe'
            h = hashlib.sha256()
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(1 << 20), b''):
                    h.update(block)
            check(h.hexdigest()==image['sha256'], 'Changed Probe image')
        os.environ['PM_HOT_RESTORE'] = hot['pack']
'''

_HOT_RESIDENT = '''    options = candidates(inv,cp,selected)
    if 'internal_hot' in cp:
        image = cp['internal_hot']['resident']
        check(image['run'] in options and image['targets']==len(selected)>0, 'Invalid hot Resident')
        options = [image['run']]
    else:
        options.append(None)
    for key in options:'''

_VERIFICATION = '''    if image is not None:
        check(generation and image['count']==len(old) and image['keys_sha256']==tr.fingerprint(old),
              'Probe image index mismatch')
        loaded = [line for line in (directory/'server.log').read_text().splitlines()
                  if line.startswith('PROBE_HEAP_LOADED ')]
        check(loaded==[f'PROBE_HEAP_LOADED {len(old)}'], 'Probe image count mismatch')
'''

_HIT = '''            if image is not None:
                markers = [line for line in trace.splitlines()
                           if line.startswith(('PROBE_PREFIX ', 'PROBE_STORED ', 'PROBE_ERROR '))]
                check(r.returncode==0 and markers==[f'PROBE_PREFIX {run} 1 hit'],
                      f'{lane} hot prefix {key} failed in {run}')
                return True
'''

_PLAN = '''        paths = {key:[tr.fingerprint([ctx,parts[:i]]) for i in range(1,len(parts)+1)]
                 for key,(ctx,parts) in found.items()}
        plan = prefix_plan(old,paths)
        for key in plan:
            replay(key)
        for attempt in range(3):
            hits = [replay(key) for key in reversed(old)]
            if all(hits):
                break
        check(all(hits), 'Not all archived prefixes hit in a single pass')'''
_HOT_PLAN = '''        if image is not None:
            plan, attempt = [], 0
            for key in reversed(old):
                replay(key)
            if not old:
                (directory/'prefixes.json').write_text(json.dumps(dict(generation=generation,keys=[])))
        else:
''' + '\n'.join('    '+line for line in _PLAN.splitlines())

_VERIFIED = '''        if image is not None:
            check(read(directory/'prefixes.json')['generation']==generation and
                  routing.generation(directory)==generation, 'Changed Probe generation')
            (directory/'hot-verified').write_text(generation)
'''

_VERIFY = '''    if 'internal_hot' in previous:
        pack = previous['internal_hot']
        image = pack['resident']
        if (receipt.get('heap')!=image['run'] or receipt.get('heap_sha256')!=image['sha256'] or
                receipt.get('selection_hash')!=image['selection_hash'] or
                receipt.get('pinned')!=image['targets'] or image['targets']<=0 or
                receipt.get('rechecked')!=0 or receipt.get('replay') is not None):
            raise ValueError('Incomplete hot Resident receipt')
        if receipt.get('probes',{}).keys()!=pack['probes'].keys():
            raise ValueError('Hot Probe receipt lanes changed')
        for lane, expected in pack['probes'].items():
            actual = receipt['probes'][lane]
            if (actual.get('heap_sha256')!=expected['sha256'] or not actual.get('generation') or
                    actual.get('count')!=expected['count'] or actual.get('keys_sha256')!=expected['keys_sha256'] or
                    actual.get('priming_requests')!=0 or actual.get('passes')!=1):
                raise ValueError('Invalid hot Probe receipt')
'''


def _before(anchor, addition):
    return anchor, addition+anchor


_HOOKS = {
    'work/probe-server': [(_PROCESS, _SERVER)],
    'task/prewarm/start.py': [_before("    if (receipt.get('targets')!=previous['verified_targets'] or", _VERIFY)],
    'task/prewarm/load.py': [
        ('def restore_prefixes(lane, number):', 'def restore_prefixes(lane, number, image=None):'),
        _before('    with tempfile.TemporaryDirectory() as tmp:', _VERIFICATION),
        _before("            matched = f'PROBE_PREFIX {run} 1 hit' in trace", _HIT),
        (_PLAN, _HOT_PLAN),
        _before("    print(lane,'validated',len(old),file=sys.stderr,flush=True)", _VERIFIED),
        ('    return dict(count=len(old),generation=generation,keys_sha256=tr.fingerprint(old),',
         '    return dict(count=len(old),generation=generation,keys_sha256=tr.fingerprint(old),\n'
         "                **({'heap_sha256':image['sha256']} if image is not None else {}),"),
        ('    for key in [*candidates(inv,cp,selected),None]:', _HOT_RESIDENT),
        _before('    resident,service,pinned,heap = start_resident(inv,cp,selected)', _CHECK_HOT),
        _before('    run = formal = None',
                "    check(hot is None or (pinned and not missing), 'Incomplete hot Resident coverage')\n"),
        ("        return restore_prefixes(lane,cp['invocations'])",
         "        return restore_prefixes(lane,cp['invocations'],hot['probes'][lane] if hot is not None else None)"),
    ],
}


def _versions(name, source):
    """Return both complete forms. Reject mixed or ambiguous edits."""
    hooks = _HOOKS[name]
    patched = any(after in source for _, after in hooks)
    text = source
    for before, after in reversed(hooks) if patched else hooks:
        old, new = (after, before) if patched else (before, after)
        require(text.count(old)==1, 'Unsupported hot overlay in '+name)
        text = text.replace(old, new)
    return (text, source) if patched else (source, text)


def _read(stage, name, expected):
    path = Path(stage)/name
    require(path.resolve()==path.absolute() and path.is_file(), 'Unsafe hot tool '+name)
    data = path.read_bytes()
    require(digest(data)==expected, 'Changed hot tool '+name)
    return data


def originals(stage, cp):
    """Fingerprint the actual tools, excluding only the private hot hooks."""
    hashes = {}
    if 'internal_hot' in cp:
        require(_HOOKS.keys()<=cp['tools'].keys(), 'Incomplete hot launcher inventory')
    for name, expected in cp['tools'].items():
        data = _read(stage, name, expected)
        if name in _HOOKS:
            original, patched = _versions(name, data.decode())
            if 'internal_hot' in cp:
                require(data==patched.encode(), 'Missing hot overlay in '+name)
            data = original.encode()
        hashes[name] = digest(data)
    return hashes


def install(stage, cp):
    """Update a private prewarm launcher and its tool hashes, idempotently."""
    require('internal_hot' in cp, 'Missing internal hot pack')
    pending = {}
    for name in _HOOKS:
        require(name in cp['tools'], 'Untracked hot tool '+name)
        source = _read(stage, name, cp['tools'][name]).decode()
        _, patched = _versions(name, source)
        if name.endswith('.py'):
            compile(patched, name, 'exec')
        if source!=patched:
            pending[name] = patched.encode()
    for name, data in pending.items():
        (Path(stage)/name).write_bytes(data)
        cp['tools'][name] = digest(data)
        if name not in cp['internal_changes']:
            cp['internal_changes'].append(name)
