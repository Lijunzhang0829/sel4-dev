"""Verify immutable exports in a fresh session over the frozen base."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from regen.checker._runtime_io import digest, durable, freeze_evidence
from regen.checker.seal_evidence import validate_seal, state_binding
from regen.management.imports import closure, isolated_checker


def verify(campaign):
    if campaign.journal.pending or campaign.budget.pending() or campaign.scheduler.running:
        raise RuntimeError('Outstanding Worker or usage')
    owners = {}
    required = {}
    for name, ws in campaign.workspaces.items():
        if ws.meta['schedule_state'] == 'retired':
            campaign.verify_retirement(ws)
            continue
        if not ws.meta['sealed'] or ws.pending_native_checks_count() or ws.meta['active_worker_id']:
            raise ValueError('Open Theory: ' + name)
        snap = ws.journal.replay_snapshot()
        state = snap['state']
        rec = campaign.seals[name]
        cert = json.loads((ws.root / 'seal-certificate.json').read_text())
        if (cert['seal_id'] != rec['seal_id'] or rec['seal_id'] != rec['sealed_state']['seal_id']
                or cert['seal_evidence'] != rec['seal_evidence'] or cert['sealed_state'] != rec['sealed_state']
                or rec['commit_id'] != snap['commit_id'] or state_binding(state) != state_binding(rec['sealed_state'])
                or ws.meta['accepted_revisions'] != rec['accepted_revisions']):
            raise ValueError('Stale publication: ' + name)
        validate_seal(cert['sealed_state'], cert['seal_evidence'], expected_imports=state['context_imports'],
                      base_session=ws.checker.base_session)
        direct = {b['theory']: b['seal_id'] for b in state['context_provider_bindings'] if b['direct']}
        if closure(campaign.seals, direct, name) != state['context_provider_bindings']:
            raise ValueError('Incomplete provider closure')
        for c in ws.package['contracts']:
            key = c['contract_id']
            if key in owners or campaign.specs.get(key) != c or key not in state['proofs']:
                raise ValueError('Invalid ownership: ' + key)
            owners[key] = name
        required[name] = rec['seal_id']
    if owners.keys() != campaign.specs.keys() or required.keys() != campaign.seals.keys():
        raise ValueError('Incomplete coverage')
    campaign.reconcile_library()
    order = closure(campaign.seals, required, None)
    t_verify_start = campaign.budget.clock()
    try:
        with TemporaryDirectory(dir=campaign.root) as tmp:
            package = campaign.workspaces[next(iter(required))].package
            with isolated_checker(campaign, Path(tmp), package) as checker:
                checker.generated_dir.mkdir(parents=True, exist_ok=True)
                for b in order:
                    ws = campaign.workspaces[b['theory']]
                    filename = b['checkpoint'] + '.thy'
                    data = (ws.checker.generated_dir / filename).read_bytes()
                    if digest(data.decode()) != b['source_hash']:
                        raise ValueError('Sealed source changed: ' + filename)
                    (checker.generated_dir / filename).write_bytes(data)
                result = freeze_evidence(checker.build_generated_session([b['checkpoint'] for b in order]))
                if result.get('verdict') != 'green' or result.get('session') != 'Generated_Refine':
                    raise RuntimeError('Clean build failed: ' + result.get('diagnostic', ''))
    finally:
        campaign.budget.record_phase_duration('final_verification', campaign.budget.clock() - t_verify_start)
    report = campaign.report()
    if (report['fixed_specs_total'] != len(owners) or report['fixed_specs_completed'] != len(owners)
            or report['model_api_tokens']['total_api_tokens'] != campaign.budget.tokens()):
        raise ValueError('Metrics disagree with frozen coverage or budget ledger')
    theory_files = {
        b['checkpoint']: {
            'theory': b['theory'],
            'seal_id': b['seal_id'],
            'source_hash': b['source_hash'],
        }
        for b in order
    }
    seal = dict(campaign=campaign.identity, theories=required, theory_files=theory_files,
                ownership=owners, build=result, metrics=report)
    seal['repository_seal'] = digest(seal)
    durable(campaign.root / 'repository-seal.json', seal)
    return seal
