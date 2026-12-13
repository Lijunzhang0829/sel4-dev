"""Conditional sketch checking via BatchWorker disposable admissions (C3).

Temporarily admits specified unproved local helpers with `sorry` strictly inside
BatchWorker's disposable `sketch` transaction. Never alters BatchWorker's
committed prefix, never records Local GREEN, never publishes Proof Experience,
and never records actual helper consumption.
"""
from pathlib import Path
import time

from regen.checker._runtime_io import digest, durable, freeze_evidence
from regen.checker.batch_checker import BatchWorker, body
from regen.checker.isabelle_node_checker import wrap_context
from regen.construction.document import parse


def run_conditional_sketch(package, state, source, checker, *, target_entry_id,
                           helper_ids, output_dir, label=None):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    imports = checker.imports()
    entries, proofs = parse(source, package, imports)
    by_id = {e['id']: e for e in entries}
    positions = {e['id']: idx for idx, e in enumerate(entries)}

    if target_entry_id not in by_id:
        raise ValueError(f'unknown sketch target_entry_id: {target_entry_id}')
    if target_entry_id in state['proofs']:
        raise ValueError(f'sketch target is already Local GREEN: {target_entry_id}')
    if target_entry_id not in proofs:
        raise ValueError('sketch target requires a draft consumer proof body, not oops')
    if not isinstance(helper_ids, list) or not helper_ids or len(set(helper_ids)) != len(helper_ids):
        raise ValueError('helper_ids must be a nonempty list of unique local helper IDs')

    admitted_helpers = []
    for hid in helper_ids:
        if hid not in by_id or by_id[hid]['role'] == 'contract':
            raise ValueError(f'sketch helper must be a declared local auxiliary: {hid}')
        if positions[hid] >= positions[target_entry_id]:
            raise ValueError(f'sketch helper {hid} must appear before consumer {target_entry_id}')
        if hid not in state['proofs']:
            admitted_helpers.append(by_id[hid])

    if not admitted_helpers:
        raise ValueError('all selected helpers are already Local GREEN; use check_theory directly')

    theory_label = label or ('Batch_Check_' + digest(imports)[:16])
    # Build exact certified prefix source matching proof_batches._render
    from regen.checker.proof_batches import _render
    prefix_source = _render(
        state['graph'],
        state['proofs'],
        imports,
        theory_label,
        base_session=getattr(checker, 'base_session', 'Semantic_Base'),
    )

    saved_work = checker.work_dir
    worker = getattr(checker, '_batch_worker', None)
    try:
        if (worker is None or worker.closed or worker.process.poll() is not None
                or worker.imports != imports or not worker.can_align(body(prefix_source))):
            if worker is not None:
                worker.close()
            checker.work_dir = output_dir / 'worker'
            checker.work_dir.mkdir(parents=True, exist_ok=True)
            names = {n['id']: n['name'] for n in state['graph']['nodes']}
            worker = BatchWorker(
                checker,
                prefix_source,
                [names[k] for k in state['accepted_order']],
                imports,
            )
            checker._batch_worker = worker
        worker.align(body(prefix_source))

        # Append temporary helper `sorry` blocks + consumer draft proof
        sketch_blocks = []
        admitted_names = []
        for h in admitted_helpers:
            admitted_names.append(h['name'])
            sketch_blocks.append(wrap_context(h.get('context', []), h['statement'] + '\n  sorry'))
        target = by_id[target_entry_id]
        sketch_blocks.append(
            wrap_context(target.get('context', []), target['statement'] + '\n' + proofs[target_entry_id].strip())
        )
        head = prefix_source.rsplit('\nend\n', 1)[0]
        sketch_source = head + '\n\n' + '\n\n'.join(sketch_blocks) + '\n\nend\n'
        t0 = time.monotonic()
        raw = worker.check_sketch(sketch_source, admitted_names)
    finally:
        checker.work_dir = saved_work

    closed = raw.get('verdict') == 'green' and raw.get('diagnostic') == 'CONDITIONAL'
    receipt = {
        'status': 'conditional_closed' if closed else 'sketch_failed',
        'conditional_closed': closed,
        'publishable': False,
        'local_green_granted': False,
        'experience_published': False,
        'consumption_recorded': False,
        'target_entry_id': target_entry_id,
        'admitted_helper_ids': [h['id'] for h in admitted_helpers],
        'admitted_helper_names': admitted_names,
        'wall_ms': round((time.monotonic() - t0) * 1000),
        'check': freeze_evidence(raw),
    }
    receipt['sketch_receipt_id'] = 'sketch:' + digest(receipt)[:20]
    durable(output_dir / 'sketch-receipt.json', receipt, immutable=True)
    return receipt
