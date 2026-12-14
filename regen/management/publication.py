"""Asynchronous, fenced transfer from a Theory lease to a seal job."""
import errno
from uuid import uuid4

from regen.checker._runtime_io import durable, digest
from regen.checker.seal_evidence import validate_seal
from regen.construction.agent_harness import seal_theory_with_isabelle


def submit(campaign, ws, epoch, source_sha):
    with ws.exclusive_change(epoch), ws._lock:
        store, state = ws._store()
        store.checked_source(source_sha)
        missing = [c['contract_id'] for c in ws.package['contracts'] if c['contract_id'] not in state['proofs']]
        if missing or not ws.package['contracts']:
            raise ValueError(f'Cannot seal empty or unfinished Theory: {missing}')
        if set(state['proofs']) != {n['id'] for n in state['graph']['nodes']}:
            raise ValueError('Unproved committed declarations')
        for binding in state['context_provider_bindings']:
            if campaign.seals[binding['theory']]['seal_id'] != binding['seal_id']:
                raise ValueError('Missing pinned provider')
        tx = uuid4().hex
        dropped = [n['id'] for n in store.read()['entries'] if n['id'] not in state['proofs']]
        head = ws.journal._verified['commit_id']
        campaign.journal.add('sealing', theory=ws.theory_id, tx_id=tx, head=head,
                             draft=source_sha, excluded_helpers=dropped)
        ws.meta.update(schedule_state='sealing', seal_tx=tx, seal_head=head,
                       active_worker_id=None, lease_epoch=epoch + 1)
        ws._save_meta()
        campaign.start_seal(ws)
        return {'status': 'sealing', 'tx_id': tx}


def publish(campaign, ws):
    snap = ws.journal.replay_snapshot()
    providers = [campaign.seals[b['theory']] for b in snap['state']['context_provider_bindings']]
    tx = ws.meta['seal_tx']
    for attempt in range(campaign.seal_retries + 1):
        try:
            record = seal_theory_with_isabelle(ws, provider_records=providers, archive=False)
            break
        except (TimeoutError, OSError, RuntimeError) as exc:
            transient = (isinstance(exc, (TimeoutError, ConnectionError))
                         or isinstance(exc, OSError) and exc.errno in {errno.EINTR, errno.EAGAIN, errno.EBUSY}
                         or isinstance(exc, RuntimeError) and any(
                             s in str(exc).lower() for s in ('timeout', 'timed out')))
            if not transient or attempt == campaign.seal_retries or campaign.budget.exhausted():
                raise
            campaign.journal.add('seal_retryable', theory=ws.theory_id, tx_id=tx, reason=str(exc))
            if campaign.stopping.wait(min(2 ** attempt, 10)):
                raise RuntimeError('Stopped during seal retry') from exc
    with ws._lock:
        if (ws.meta['seal_tx'] != tx or ws.meta['schedule_state'] != 'sealing'
                or ws.journal.replay_snapshot()['commit_id'] != ws.meta['seal_head']):
            raise ValueError('Superseded seal snapshot')
        validate_seal(record['sealed_state'], record['seal_evidence'],
                      expected_imports=snap['state']['context_imports'], base_session=ws.checker.base_session)
        path = ws.root / 'publication.json'
        durable(path, record)
        campaign.journal.add('published', theory=ws.theory_id, tx_id=tx, checksum=digest(record))
        campaign.seals[ws.theory_id] = record
        ws.seal_and_archive()
    from regen.management.storage import reclaim
    reclaim(campaign, ws)
    campaign.deliver_library(ws, lambda: campaign.library.reconcile_from_journals([ws], [record]))
    return record
