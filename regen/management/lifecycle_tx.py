"""Ownership decisions and empty-Theory retirement."""
from copy import deepcopy
from tempfile import TemporaryDirectory
from pathlib import Path

from regen.checker._runtime_io import digest, durable
from regen.checker.check_executor import CURRENT_RESOURCES
from regen.construction.workspace import migrate_unstarted_spec, MigrationRejectedError
from regen.planning.schema import NAME_RE, collect_upstream_theory_names


def validate_new_name(campaign, src, name):
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise MigrationRejectedError('Invalid new Theory name')
    if not hasattr(campaign, '_upstream_names'):
        upstream = collect_upstream_theory_names(
            {}, premise_database=campaign.library.foundation_db_path,
            base_import=src.package['required_base_import'],
            checker_context=dict(base_import=src.checker.base_import,
                                 semantic_workspace=getattr(src.checker, 'semantic_workspace', None),
                                 l4v=getattr(src.checker, 'l4v_dir', None)))
        campaign._upstream_names = {n.lower() for n in upstream}
    low = name.lower()
    if (low in campaign._upstream_names or low in {n.lower() for n in campaign.workspaces}
            or low.startswith(('generated_', 'complete_', 'batch_check_'))):
        raise MigrationRejectedError('Reserved, upstream or duplicate Theory name: ' + name)


def retirement_checks(campaign, ws):
    state = ws.journal.replay()
    ledger = ws.meta['consumption_ledger']
    return dict(
        empty=not ws.package['contracts'] and not ws.meta['spec_status']
              and sorted(k for other in campaign.workspaces.values() for k in other.package['contract_ids'])
                  == sorted(campaign.specs),
        no_proofs=not state['proofs'] and not ledger['helpers'] and not ws._store()[0].read()['proofs'],
        unpublished=ws.theory_id not in campaign.seals and not ledger['actual_consumptions'],
        independent=not any(ws.theory_id in other.bound_provider_theories()
                            for other in campaign.workspaces.values()),
        idle=not (ws.meta['active_worker_id'] or ws.pending_native_checks_count()
                  or ws._migration_draining or ws._closing_epoch or ws.meta['schedule_state'] == 'sealing'),
        archived=(ws.root / 'retirement.json').is_file(),
    )


def verify_retirement(campaign, ws):
    import json
    record = json.loads((ws.root / 'retirement.json').read_text())
    if (not all(retirement_checks(campaign, ws).values())
            or record['head'] != ws.journal.replay_snapshot()['commit_id']
            or record['draft'] != ws.current_draft_sha256()
            or not any(e['kind'] == 'retired' and e['theory'] == ws.theory_id
                       and e['checksum'] == digest(record) for e in campaign.journal.events)):
        raise ValueError('Invalid retirement: ' + ws.theory_id)


def retire(campaign, ws):
    with ws._lock:
        if ws.package['contracts']:
            return
        if ws.meta['schedule_state'] == 'retired':
            verify_retirement(campaign, ws)
        else:
            checks = retirement_checks(campaign, ws)
            if not all(v for k, v in checks.items() if k != 'archived'):
                campaign.scheduler.blocked[ws.theory_id] = 'Retirement pending: ' + ', '.join(
                    k for k, v in checks.items() if k != 'archived' and not v)
                return
            record = dict(theory=ws.theory_id, head=ws.journal.replay_snapshot()['commit_id'],
                          draft=ws.current_draft_sha256(), cost=ws.meta['cost_ledger'],
                          checkpoint=ws.meta.get('checkpoint'), checks=dict(checks, archived=True))
            durable(ws.root / 'retirement.json', record)
            campaign.journal.add('retired', theory=ws.theory_id, checksum=digest(record))
            ws.meta['schedule_state'] = 'retired'
            ws._save_meta()
        campaign.scheduler.blocked.pop(ws.theory_id, None)
        campaign.library.retire_theory(ws.theory_id)
        from regen.management.storage import reclaim
        reclaim(campaign, ws)


def migrate(campaign, src, epoch, spec_id, target, reason):
    with src._lock:
        src._assert_lease(epoch)
    create = isinstance(target, dict)
    if create:
        name = target['new_theory']
        if not reason.strip():
            raise MigrationRejectedError('Missing new Theory justification')
        validate_new_name(campaign, src, name)
    else:
        name = target
    if create:
        slot = f'Generated_{len(campaign.workspaces)+1:02d}.thy'
        pkg = dict(theory=name, contracts=[], contract_ids=[], file_slot=slot,
                   required_base_import=src.package['required_base_import'])
        with TemporaryDirectory(dir=campaign.root) as tmp:
            from regen.construction.workspace import TheoryWorkspace
            dst = TheoryWorkspace(Path(tmp), name, pkg, checker_factory=campaign.factory,
                                  pool=campaign.pool, run_id=campaign.id)
            try:
                result = move(campaign, src, dst, spec_id, epoch, create=True)
            finally:
                campaign.pool.discard_checker(dst.checker)
        dst = campaign.open_workspace(name, result.pop('package'))
        campaign.scheduler.enqueue(dst)
    else:
        dst = campaign.workspaces[name]
        if dst.meta['schedule_state'] not in ('running', 'unattempted', 'suspended'):
            raise MigrationRejectedError('Unavailable migration target')
        result = move(campaign, src, dst, spec_id, epoch)
    return result


def move(campaign, src, dst, spec_id, epoch, create=False):
    def decide(key, changes):
        images = []
        for ws, package, state, draft in changes:
            meta = deepcopy(ws.meta)
            if ws is src:
                meta['spec_status'].pop(key)
            else:
                meta['spec_status'][key] = 'unstarted'
            meta['ownership_revision'] += 1
            if meta['checkpoint']:
                meta['checkpoint']['unresolved_specs'] = [cid for cid in package['contract_ids']
                                                           if cid not in state['proofs']]
            fresh = create and ws is dst
            images.append(dict(package=package, state=state, draft=draft, meta=meta,
                               parent=None if fresh else ws.journal.replay_snapshot()['commit_id'],
                               event='initial' if fresh else 'ownership_migration',
                               evidence=dict(spec=key, source=src.theory_id, target=dst.theory_id)))
        campaign.journal.commit(images, campaign.workspaces)
        result = dict(migrated_spec_id=key, source_theory=src.theory_id, target_theory=dst.theory_id)
        if create:
            result['package'] = images[1]['package']
        return result

    def preflight(index):
        from regen.management.storage import restore_context
        restore_context(campaign, dst)
        token = CURRENT_RESOURCES.set(campaign.pool.resources)
        try:
            checked = dst.checker.check_declarations(index)
        finally:
            CURRENT_RESOURCES.reset(token)
        if checked['verdict'] != 'green':
            raise MigrationRejectedError('Destination preflight failed: ' + checked.get('diagnostic', ''))

    return migrate_unstarted_spec(src, dst, spec_id, decide=decide, lease_epoch=epoch, preflight=preflight)
