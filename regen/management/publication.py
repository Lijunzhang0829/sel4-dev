"""Asynchronous, fenced transfer from a Theory lease to a seal job."""
import errno
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from regen.checker._runtime_io import durable, digest, freeze_evidence
from regen.checker.checker_policy import policy_binding
from regen.checker.native_check_receipt import checker_binding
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


def _audit_hashes(result):
    # bind_seal reads the raw TSVs after both builds. They must still be the
    # same files the successful cold audit parsed, even across a restart.
    paths = result['complete_theory_audit']['proof_dependency_paths']
    return {key: hashlib.sha256(Path(row['raw']).read_bytes()).hexdigest()
            for key, row in paths.items()}


class SealPaused(Exception):
    """Keep the current decision in sealing so recovery can continue it."""


class SealStages:
    """Cache only successful, journal-bound evidence for this sealing decision."""

    def __init__(self, campaign, workspace, snapshot):
        self.campaign = campaign
        self.journal = campaign.journal
        self.directory = workspace.root / 'seal-stages'
        checker = workspace.checker
        binding = digest(dict(campaign=campaign.identity, head=snapshot['commit_id'],
                              providers=snapshot['state']['context_provider_bindings'],
                              checker=checker_binding(checker), policy=policy_binding(vars(checker)),
                              protocol=getattr(checker, 'native_check_protocol', None)))
        self.scope = dict(theory=workspace.theory_id, tx_id=workspace.meta['seal_tx'], binding=binding)
        self.receipts = {event['phase']: event for event in self.journal.events
                         if event['kind'] == 'seal_stage' and event.get('checksum')
                         and all(event.get(k) == v for k, v in self.scope.items())}

    def _load(self, phase, path):
        event = self.receipts.get(phase)
        if not event or not path.is_file():
            return None
        result = json.loads(path.read_text())
        if digest(result) != event['checksum']:
            # A crash can replace the cache before its new journal event.
            # No receipt authorizes these bytes, so rerun this phase.
            return None
        if phase == 'audit':
            try:
                if _audit_hashes(result) != event['audit_hashes']:
                    return None
            except FileNotFoundError:
                return None
        self.journal.add('seal_stage_reused', **self.scope, phase=phase, checksum=event['checksum'])
        return result

    def run(self, phase, operation, *args):
        if self.campaign.pausing or self.campaign.stopping.is_set() or self.campaign.budget.exhausted():
            raise SealPaused
        path = self.directory / (phase + '.json')
        result = self._load(phase, path)
        if result is not None:
            return result
        options = {'monitor_progress': True} if phase == 'audit' else {}
        result = freeze_evidence(operation(*args, **options))
        fields = {key: result[key] for key in ('verdict', 'returncode', 'wall_ms', 'timeout_seconds',
                                                'timeout_scope', 'audit_progress') if key in result}
        # A provider heap is mutable. Its receipt alone cannot restore it.
        if phase != 'provider_build' and result['verdict'] == 'green' and result['returncode'] == 0:
            if phase == 'audit':
                fields['audit_hashes'] = _audit_hashes(result)
            durable(path, result)
            fields['checksum'] = digest(result)
        event = self.journal.add('seal_stage', **self.scope, phase=phase, **fields)
        if 'checksum' in fields:
            self.receipts[phase] = event
        return result


def publish(campaign, ws):
    snap = ws.journal.replay_snapshot()
    if ws.theory_id in campaign.seals:
        return campaign.seals[ws.theory_id]
    providers = [campaign.seals[b['theory']] for b in snap['state']['context_provider_bindings']]
    tx = ws.meta['seal_tx']
    if ws.meta['schedule_state'] != 'sealing' or snap['commit_id'] != ws.meta['seal_head']:
        raise ValueError('Superseded seal snapshot')
    stages = SealStages(campaign, ws, snap)
    retries = sum(event['kind'] == 'seal_retryable' and event.get('tx_id') == tx
                  for event in campaign.journal.events)
    for attempt in range(retries, campaign.seal_retries + 1):
        try:
            record = seal_theory_with_isabelle(ws, provider_records=providers, archive=False, stages=stages)
            break
        except SealPaused:
            return dict(status='partial', reason='seal_paused')
        except (TimeoutError, OSError, RuntimeError) as exc:
            transient = (isinstance(exc, (TimeoutError, ConnectionError))
                         or isinstance(exc, OSError) and exc.errno in {errno.EINTR, errno.EAGAIN, errno.EBUSY}
                         or isinstance(exc, RuntimeError) and any(
                             s in str(exc).lower() for s in ('timeout', 'timed out')))
            if not transient or attempt == campaign.seal_retries or campaign.budget.exhausted():
                raise
            campaign.journal.add('seal_retryable', theory=ws.theory_id, tx_id=tx, reason=str(exc))
            if campaign.stopping.wait(min(2 ** attempt, 10)):
                return dict(status='partial', reason='seal_paused')
    else:
        raise RuntimeError('Seal retries exhausted')
    with ws._lock:
        if ws.theory_id in campaign.seals:
            return campaign.seals[ws.theory_id]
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
    # The durable publication embeds the completed evidence. Its intermediate
    # copies are dispensable and can be large for automation-heavy theories.
    for phase in ('complete', 'audit', 'sealed_build'):
        try:
            (stages.directory / (phase + '.json')).unlink(missing_ok=True)
        except OSError as exc:
            campaign.telemetry.emit('archive_warning', ws.theory_id, error=str(exc))
    from regen.management.storage import reclaim
    reclaim(campaign, ws)
    campaign.deliver_library(ws, lambda: campaign.library.reconcile_from_journals([ws], [record]))
    return record
