"""A cutoff is an immutable selection of accepted commits, never a draft."""
from copy import copy, deepcopy
import json
from pathlib import Path
import tempfile

from regen.checker._runtime_io import durable, digest
from regen.checker.seal_evidence import _checkpoint_theory_name
from regen.infrastructure.incremental_log import read_artifact


def frozen_head(ws, cutoff, transactions):
    # The post-publication timestamp is taken under the append lock. A
    # multi-owner transaction becomes visible only after its applied record.
    for n, row in reversed(list(enumerate(ws.journal.replay_snapshot()['records'], 1))):
        cid = row['commit_id']
        when = ws.journal.published_ms.get(cid, -1)
        if row['event'] not in ('initial', 'document'):
            ev = read_artifact(ws.journal.directory / 'commits' / f'{n:06d}.json')['evidence']
            when = transactions.get(ev.get('tx_id'), when)
        if when < cutoff:
            return ws.journal.replay_snapshot(commit_id=cid)
    return None


def freeze(c, cutoff, reason):
    segment = c.budget.interval
    parent = c.root / 'snapshots'
    parent.mkdir(exist_ok=True)
    target = parent / f'segment-{segment:04d}'
    transactions = {e['tx_id']: e.get('charged_elapsed_ms', -1)
                    for e in c.journal.events if e['kind'] == 'applied'}
    heads, files, specs, sources = {}, {}, {}, {}
    order = []
    for name, ws in c.workspaces.items():
        snap = frozen_head(ws, cutoff, transactions)
        if not snap:
            continue
        state = snap['state']
        graph, proofs = deepcopy(state['graph']), state['proofs']
        stem = _checkpoint_theory_name(graph['file_slot'])
        bindings = state['context_provider_bindings']
        heads[name] = dict(commit=snap['commit_id'], providers=bindings, stem=stem)
        for node in graph['nodes']:
            if node['role'] == 'contract':
                key = node['id']
                if key in specs:
                    raise ValueError('Conflicting frozen ownership')
                specs[key] = dict(theory=name, accepted=key in proofs, checked_refutation=None)
        if not proofs:
            continue
        graph['nodes'] = [n for n in graph['nodes'] if n['id'] in proofs]
        graph['execution_order'] = list(state['accepted_order'])
        graph['accepted_order'] = list(state['accepted_order'])
        if set(graph['execution_order']) != set(proofs):
            raise ValueError('Incomplete accepted order')
        renderer = copy(ws.checker)
        renderer.previous_theories = [b['checkpoint'] for b in bindings]
        renderer.direct_provider_theories = [b['checkpoint'] for b in bindings if b['direct']]
        source = renderer.complete_source(graph, proofs, theory_name=stem)
        sources[stem] = source
        files[stem] = digest(source)
        for t in renderer.previous_theories + [stem]:
            if t not in order:
                order.append(t)
    if set(specs) != set(c.specs) or set(order) != set(files):
        raise ValueError('Incomplete snapshot closure or ownership')
    for head in heads.values():
        for b in head['providers']:
            if files.get(b['checkpoint']) != b['source_hash']:
                raise ValueError('Snapshot provider differs from pinned export')
    base = next(iter(c.workspaces.values())).checker.base_session
    with c.budget.lock:
        usage = list(map(dict, c.budget.db.execute(
            'SELECT * FROM turn_receipts WHERE charged_elapsed_ms < ? ORDER BY operation_id,turn_seq', (cutoff,))))
    post_cutoff = list(map(dict, c.budget.db.execute(
        'SELECT operation_id,turn_seq,charged_elapsed_ms FROM turn_receipts WHERE segment_id=? AND charged_elapsed_ms>=?',
        (segment,cutoff))))
    body = dict(receipts_after_cutoff=post_cutoff, campaign=c.id, segment=segment, cutoff_ms=cutoff, reason=reason, heads=heads,
                specs=specs, files=files, order=order, base=base, receipts_hash=digest(usage),
                observed_tokens=sum(t['input_tokens'] + t['output_tokens'] for t in usage),
                unknown_usage=[x['id'] for x in c.budget.unknown_usage()],
                pending=[x['id'] for x in c.budget.pending()])
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        folder = Path(tmp) / 'projection'
        folder.mkdir()
        for stem, source in sources.items():
            (folder / (stem + '.thy')).write_text(source)
        (folder / 'ROOT').write_text(f'session Generated_Refine = {base} +\n' +
                                     ('  theories\n    ' + '\n    '.join(order) + '\n' if order else ''))
        durable(folder / 'manifest.json', dict(body, snapshot_id=digest(body)), immutable=True)
        folder.rename(target)
    return target


def audit(root, folder, ctx):
    """Cold build from frozen bytes, no repair, no Campaign or model client."""
    from regen.management.__main__ import checker_factory
    from regen.checker.heap_integrity import manifest
    m = json.loads((folder / 'manifest.json').read_text())
    identity = json.loads((root / 'campaign.json').read_text())
    sid = m.pop('snapshot_id')
    events = [json.loads(p.read_text()) for p in sorted((root/'management').glob('*.json'))]
    anchor = previous = None
    for seq, event in enumerate(events, 1):
        checksum = event.pop('event_sha256')
        if (digest(event) != checksum or event['campaign'] != identity['id']
                or event['seq'] != seq or event['parent'] != previous):
            raise ValueError('Invalid cutoff journal')
        previous = checksum
        if event['kind'] == 'cutoff' and event['snapshot'] == sid:
            anchor = checksum
    if not anchor:
        raise ValueError('Unanchored snapshot')
    env = identity['identity']['environment']
    if (digest(m) != sid or identity['id'] != m['campaign'] or ctx['base_session'] != m['base']
            or ctx['checker_context_id'] != env['context'] or digest(manifest(ctx['heaps'])) != env['heaps']):
        raise ValueError('Cutoff identity mismatch')
    with tempfile.TemporaryDirectory() as tmp:
        temp = Path(tmp)
        checker = checker_factory(ctx)(temp, temp/'work', temp/'heaps', dict(required_base_import=ctx['base_import']))
        for stem in m['order']:
            if not stem.isidentifier():
                raise ValueError('Invalid snapshot file')
            raw = (folder / (stem + '.thy')).read_bytes()
            if digest(raw.decode()) != m['files'][stem]:
                raise ValueError('Changed cutoff source')
            (checker.generated_dir / (stem + '.thy')).write_bytes(raw)
        result = checker.build_generated_session(m['order']) if m['order'] else {'verdict': 'empty'}
    ok = result['verdict'] == 'green'
    return dict(snapshot_id=sid, build=result['verdict'], checked_refutations=[],
                positive=[k for k, s in m['specs'].items() if ok and s['accepted']])
