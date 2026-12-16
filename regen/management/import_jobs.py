"""Transfer a quiescent consumer lease to Management for a durable import."""
from uuid import uuid4

from regen.checker._runtime_io import digest
from regen.construction.workspace import ReservedByPendingCheckError
from regen.management.imports import import_provider


class _PauseImport(Exception):
    """Leave the request queued so it can resume from its original inputs."""


def owns_handoff(ws, worker):
    with ws._lock:
        pending = ws.meta.get('pending_import')
        latest = ws.meta.get('import_receipts', {}).get(ws.meta.get('last_import'))
        return any(item and item.get('worker') == worker for item in (pending, latest))


def status(ws, request_id, checksum=None):
    if not isinstance(request_id, str) or not 0 < len(request_id) <= 128:
        raise ValueError('Invalid request_id')
    with ws._lock:
        record = ws.meta.get('import_receipts', {}).get(request_id)
        if record is None:
            record = ws.meta.get('pending_import')
        if not record or record['request_id'] != request_id:
            raise KeyError('Unknown import request')
        if checksum is not None and record['checksum'] != checksum:
            raise ValueError('Conflicting request_id payload')
        return dict(request_id=request_id, **record['result'])


def submit(campaign, ws, epoch, request_id, provider, seal_id, expected, reason):
    if not all(isinstance(x, str) for x in (provider, seal_id, reason)):
        raise ValueError('Invalid import parameters')
    checksum = digest([provider, seal_id, expected, reason])
    if request_id is None:
        request_id = digest([ws.theory_id, epoch, checksum])
    with ws._lock:
        try:
            return status(ws, request_id, checksum)
        except KeyError:
            pass
        ws._assert_lease(epoch)
        if ws.pending_native_checks_count():
            raise ReservedByPendingCheckError('Collect pending checks before requesting an import')
        if provider == ws.theory_id or campaign.seals.get(provider, {}).get('seal_id') != seal_id:
            raise ValueError('Expected a sealed provider with matching seal_id')
        snap = ws.journal.replay_snapshot()
        if expected != snap['state']['context_revision']:
            raise ValueError('Stale context revision')
        # The new lease has no model or budget reservation. The old RPC server can
        # only replay its request or read status, even if its reply was lost.
        job_id = 'import:' + uuid4().hex
        task = dict(request_id=request_id, checksum=checksum, provider=provider, seal_id=seal_id,
                    expected=expected, reason=reason, head=snap['commit_id'],
                    draft=ws.current_draft_sha256(), ownership=ws.meta['ownership_revision'],
                    worker=ws.meta['active_worker_id'], epoch=epoch + 1,
                    result=dict(status='importing', job_id=job_id, stage='queued'))
        previous = ws.meta
        ws.meta = dict(previous, schedule_state='importing', active_worker_id=job_id,
                       lease_epoch=epoch + 1, pending_import=task)
        try:
            ws._save_meta()
        except BaseException:
            ws.meta = previous
            raise
        response = status(ws, request_id)
        start(campaign, ws)
        return response


def start(campaign, ws):
    task = ws.meta['pending_import']
    job_id = task['result']['job_id']
    if (ws.meta['active_worker_id'] != job_id or ws.meta['lease_epoch'] != task['epoch']
            or ws.meta['ownership_revision'] != task['ownership']):
        raise ValueError('Invalid import lease')
    try:
        campaign.jobs[('import', job_id)] = campaign.background.submit(_run, campaign, ws, task)
    except BaseException:
        # Submission can fail after queue insertion. Retain the lease, never enqueue twice.
        campaign.pause('import_submission_failed')
        campaign.stop()
        raise


def _run(campaign, ws, task):
    epoch = task['epoch']
    job_id = task['result']['job_id']

    def progress(stage):
        with ws._lock:
            ws._assert_current(epoch)
            if campaign.pausing or campaign.stopping.is_set() or campaign.budget.exhausted():
                raise _PauseImport
            task['result']['stage'] = stage
        campaign.telemetry.emit('import_stage', ws.theory_id, task['worker'], job_id, stage=stage)

    try:
        with campaign.telemetry.observe('import', ws.theory_id, task['worker']):
            result = _execute(campaign, ws, task, progress)
        with ws._lock:
            ws._assert_current(epoch)
            receipt = dict(request_id=task['request_id'], checksum=task['checksum'], worker=task['worker'],
                           result=dict(job_id=job_id, provider=task['provider'], **result))
            # Persist the receipt and release the lease in the same metadata write.
            previous = ws.meta
            receipts = dict(previous.get('import_receipts', {}))
            receipts[task['request_id']] = receipt
            ws.meta = dict(previous, import_receipts=receipts, last_import=task['request_id'])
            del ws.meta['pending_import']
            try:
                checkpoint = ws.yield_theory(lease_epoch=epoch,
                                             summary=f"Import {task['provider']}: {result['status']}")
            except BaseException:
                # The exiting worker can still persist its cost ledger. Preserve
                # the complete pending request if the checkpoint write failed.
                ws.meta = previous
                raise
        campaign.on_yield(workspace=ws, checkpoint=checkpoint)
        campaign.telemetry.emit('import_finished', ws.theory_id, task['worker'], job_id, **result)
        return receipt['result']
    except _PauseImport:
        campaign.telemetry.emit('import_paused', ws.theory_id, task['worker'], job_id)
        return dict(status='paused', job_id=job_id)
    except BaseException as exc:
        campaign.handle_storage_error(exc)
        campaign.stop()
        raise


def _execute(campaign, ws, task, progress):
    snap = ws.journal.replay_snapshot()
    state = snap['state']
    expected = task['expected']
    if task['result']['stage'] == 'committed':
        # Journal.apply restored the new context before the crash. Never replay
        # a successful revalidation or charge a second revision.
        if state['context_revision'] != expected + 1 or not any(
                b['direct'] and b['theory'] == task['provider'] and b['seal_id'] == task['seal_id']
                for b in state['context_provider_bindings']):
            raise ValueError('Committed import differs from receipt')
        return dict(status='imported', context_revision=expected + 1)
    if snap['commit_id'] != task['head'] or ws.current_draft_sha256() != task['draft']:
        raise ValueError('Import inputs changed during handoff')
    progress('preparing')
    try:
        answer = import_provider(campaign, ws, task['epoch'], task['provider'], task['seal_id'],
                                 expected, task['reason'], progress=progress)
        return dict(status=answer['status'], context_revision=answer['context_revision'])
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        if (ws._recovery_required or campaign.handle_storage_error(exc)
                or ws.meta['pending_import']['result']['stage'] == 'committed'):
            raise
        return dict(status='import_failed', context_revision=expected,
                    error_type=type(exc).__name__, error=str(exc)[:512])
