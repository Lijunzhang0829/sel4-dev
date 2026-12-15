"""Per-entry isolated document checks with sequential GREEN promotion (C1 & C5b).

Open non-target slots are always isolated as `oops` (never `sorry`), so an
unproved or failed predecessor can never leak as an admitted premise. Within a
multi-entry batch, entries are checked in document order; each newly accepted
entry immediately joins the certified prefix for subsequent entries in the batch.
"""
from copy import deepcopy
from pathlib import Path
from time import monotonic

from regen.checker._runtime_io import durable
from regen.checker.check_tasks import NativePreparationError, check_cancelled
from regen.checker.proof_batches import classify_native_failure, recoverable_native_watchdog
from regen.construction.document import (
    block,
    candidate,
    check_document,
    header,
    same_document_context,
    source_hash,
    validate_document_commit,
)

POLICY = 'independent-document-entries-v1'


def selected_new_entries(state, proposed):
    """Return independently checkable new proof bodies in document order."""
    if not same_document_context(state, proposed):
        return []
    if any(proposed['proofs'].get(k) != v for k, v in state['proofs'].items()):
        return []
    before = {n['id']: n for n in state['graph']['nodes']}
    after = {n['id']: n for n in proposed['graph']['nodes']}
    if any(after.get(k) != before[k] for k in state['proofs']):
        return []
    return [k for k in proposed['accepted_order'] if k not in state['proofs']]


def run_independent_checks(package, state, source, checker, directory, *,
                           commit_entry, evidence_origin=None):
    """Check each candidate entry in isolation against the growing GREEN prefix."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    evidence_origin = evidence_origin or {}
    proposed = candidate(package, state, source, checker.imports())
    after = {n['id']: n for n in proposed['graph']['nodes']}
    keys = selected_new_entries(state, proposed)
    if not keys:
        return {
            'status': 'nothing_to_check',
            'new_green': [],
            'entry_results': [],
            'independent_entries': {'policy': POLICY, 'selected_ids': [], 'accepted_ids': []},
        }

    policy = {
        'policy': POLICY,
        'requested_source_sha256': source_hash(source),
        'selected_ids': list(keys),
        'other_open_proofs': 'oops',
        'draft_preserved': True,
    }
    durable(directory / 'policy.json', policy, immutable=True)
    durable(directory / 'original-draft.json', {'source': source}, immutable=True)

    current = state
    results = []
    accepted = []
    saved_work_dir = getattr(checker, 'work_dir', None)
    try:
        for number, key in enumerate(keys, 1):
            check_cancelled()
            nodes = {n['id']: n for n in current['graph']['nodes']}
            # Certified prefix first, then this single candidate, then remaining
            # fixed contracts (and previously declared helpers) with `oops` only.
            entries = [nodes[k] for k in current['accepted_order']] + [after[key]]
            entries += [
                n for n in proposed['graph']['nodes']
                if n['id'] not in current['proofs']
                and n['id'] != key
                and (n['role'] == 'contract' or n['id'] in nodes)
            ]
            proofs = {**current['proofs'], key: proposed['proofs'][key]}
            isolated = (
                header(package['theory'], checker.imports(), package=package)
                + ''.join(block(n, proofs.get(n['id'])) for n in entries)
                + 'end\n'
            )
            new_state = candidate(package, current, isolated, checker.imports())
            part = directory / f'{number:06d}'
            durable(part / 'candidate.json', new_state, immutable=True)
            if saved_work_dir is not None:
                checker.work_dir = part / 'isabelle'
                checker.work_dir.mkdir(parents=True, exist_ok=True)

            t0 = monotonic()
            evidence = check_document(checker, current, new_state, isolated)
            evidence.update(deepcopy(evidence_origin))
            evidence['document_publication_policy'] = 'preserve-accepted-ids-v1'
            evidence['independent_entries'] = {**policy, 'entry_id': key, 'segment': number}
            check = classify_native_failure(deepcopy(evidence['check']))
            native_retry = recoverable_native_watchdog(check)
            evidence['check'] = check
            durable(part / 'check.json', evidence, immutable=True)

            if check.get('failure_scope') == 'native_preparation' and not native_retry:
                raise NativePreparationError(check.get('diagnostic', 'native preparation failed'))

            committed_revision_id = None
            if check['verdict'] == 'green':
                validate_document_commit(package, current, new_state, evidence)
                check_cancelled()
                new_state.update(
                    status='generating',
                    reason='',
                    batch_candidate=None,
                    batch_feedback={
                        'status': 'accepted',
                        'new_green': [key],
                        'independent_entries': policy,
                    },
                )
                # Critical section callback: re-verifies lease_epoch & ownership_revision
                # under the Theory lock before appending to ProofCommits!
                current, committed_revision_id = commit_entry(
                    entry_id=key,
                    entry_node=after[key],
                    old_state=current,
                    new_state=new_state,
                    evidence=evidence,
                    segment=number,
                    evidence_path=str((part / 'check.json').resolve()),
                )
                accepted.append(key)

            results.append({
                'entry_id': key,
                'name': after[key]['name'],
                'segment': number,
                'verdict': check['verdict'],
                'accepted': check['verdict'] == 'green',
                'proof_revision_id': committed_revision_id,
                'status': (
                    'audited_green' if check['verdict'] == 'green' else
                    'retryable_native_timeout' if native_retry else 'failed'
                ),
                'diagnostic': check.get('diagnostic', ''),
                'dependency_status': check.get('dependency_status', 'uncollected'),
                'signature_status': check.get('signature_status', 'uncollected'),
                'fact_dependencies': deepcopy(check.get('fact_dependencies')),
                'fact_signatures': deepcopy(check.get('fact_signatures')),
                'worker': check.get('worker'),
                'request_id': (check.get('native_receipt') or {}).get('request_id'),
                'native_progress': deepcopy(check.get('native_progress')),
                'check_wall_seconds': round(monotonic() - t0, 4),
                'evidence_path': str((part / 'check.json').resolve()),
                'observation_ref': {
                    'task_id': evidence_origin.get('task_id'),
                    'entry_id': key,
                    'segment': number,
                    'source_sha256': policy['requested_source_sha256'],
                    'context_revision': current.get('context_revision', 0),
                },
            })

            # A discarded native process would require another cold prefix replay.
            # Return the watchdog evidence now and mark the remaining entries untested.
            if native_retry or (
                check.get('failure_scope') not in (None, '', 'candidate', 'proof-search')
                or check.get('verdict') == 'infrastructure_error'
            ):
                break
    finally:
        if saved_work_dir is not None:
            checker.work_dir = saved_work_dir

    untested = keys[len(results):]
    for key in untested:
        results.append({
            'entry_id': key,
            'name': after[key]['name'],
            'verdict': 'not_checked',
            'accepted': False,
            'status': 'not_reached',
        })

    summary = {
        'status': 'accepted' if len(accepted) == len(keys) else 'checked_entries',
        'new_green': accepted,
        'entry_results': results,
        'independent_entries': {
            **policy,
            'accepted_ids': accepted,
            'not_checked_ids': untested,
        },
    }
    durable(directory / 'result.json', summary, immutable=True)
    return summary
