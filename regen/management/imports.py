"""Build isolated provider contexts. Publish only after conservative full revalidation."""
from contextlib import contextmanager
from copy import deepcopy
import shutil
from uuid import uuid4

from regen.checker.check_executor import CURRENT_RESOURCES
from regen.checker._runtime_io import digest
from regen.checker.seal_evidence import validate_seal
from regen.construction.consumption import record_accepted_dependencies
from regen.construction.document import header, parse
from regen.construction.reverification import reverify
from regen.library.visibility import would_introduce_import_cycle


def closure(seals, direct, consumer):
    result = {}
    visiting = {consumer}

    def visit(name, seal_id):
        if name in visiting:
            raise ValueError('Import cycle')
        if name in result:
            if result[name]['seal_id'] != seal_id:
                raise ValueError('Provider version conflict')
            return
        seal = seals[name]
        state = seal['sealed_state']
        if seal['seal_id'] != seal_id or state['seal_id'] != seal_id or state['graph']['theory'] != name:
            raise ValueError('Wrong provider seal')
        validate_seal(state, seal['seal_evidence'], expected_imports=state['context_imports'])
        visiting.add(name)
        for b in state['context_provider_bindings']:
            visit(b['theory'], b['seal_id'])
        visiting.remove(name)
        result[name] = dict(theory=name, seal_id=seal_id, commit_id=seal['commit_id'],
                            checkpoint=seal['checkpoint_theory'], direct=name in direct,
                            source_hash=seal['seal_evidence']['source_hash'])

    for name, seal_id in direct.items():
        visit(name, seal_id)
    return list(result.values())


@contextmanager
def isolated_checker(campaign, directory, package):
    directory.mkdir(parents=True, exist_ok=True)
    checker = campaign.factory(directory, directory / 'isabelle', directory / 'heaps', package)
    token = CURRENT_RESOURCES.set(campaign.pool.resources)
    try:
        yield checker
    finally:
        CURRENT_RESOURCES.reset(token)
        campaign.pool.discard_checker(checker)


def validate_context(directory, state):
    generated, heaps = directory / 'generated', directory / 'heaps'
    if not generated.is_dir() or not heaps.is_dir():
        raise ValueError(f'Missing generated sources or heaps in {directory}')
    for binding in state['context_provider_bindings']:
        path = generated / (binding['checkpoint'] + '.thy')
        if not path.is_file() or digest(path.read_bytes().decode()) != binding['source_hash']:
            raise ValueError(f'Missing or changed provider source: {path}')


def activate(ws, state):
    directory = ws.root / 'contexts' / str(state['context_revision'])
    validate_context(directory, state)
    bindings = state['context_provider_bindings']
    ws.checker.previous_theories = [b['checkpoint'] for b in bindings]
    ws.checker.direct_provider_theories = [b['checkpoint'] for b in bindings if b['direct']]
    ws._bound_provider_theories = tuple(b['theory'] for b in bindings if b['direct'])
    ws.checker.generated_dir = directory / 'generated'
    ws.heaps_dir = ws.checker.heaps_dir = directory / 'heaps'


def rebuild_consumption(meta, state, receipts):
    ledger = meta['consumption_ledger']
    ledger['actual_consumptions'] = []
    ledger['processed_receipts'] = []
    nodes = {n['id']: n for n in state['graph']['nodes']}
    versions = meta['accepted_revisions'] = {}
    for key in state['accepted_order']:
        ev = receipts[key]
        versions[key] = ev['proof_revision_id']
        if key in ledger['helpers']:
            ledger['helpers'][key].update(accepted_revision_id=versions[key], verified_generalization=False)
        record_accepted_dependencies(ledger, theory_label=ev.get('label', ''), consumer_id=key,
                                     consumer_name=nodes[key]['name'], consumer_revision_id=versions[key],
                                     nodes_by_id=nodes, accepted_revisions=versions, check_result=ev['check'])


def import_provider(campaign, ws, epoch, provider, seal_id, expected, reason, *, progress=None):
    if would_introduce_import_cycle(campaign.library._current_import_graph(),
                                    consumer_theory=ws.theory_id, provider_theory=provider):
        raise ValueError('Import cycle')
    with ws.exclusive_change(epoch):
        snap = ws.journal.replay_snapshot()
        old = snap['state']
        direct = {b['theory']: b['seal_id'] for b in old['context_provider_bindings'] if b['direct']}
        if provider in direct:
            if direct[provider] != seal_id:
                raise ValueError('Provider version conflict')
            return dict(status='already_imported', context_revision=old['context_revision'])
        if old['context_revision'] != expected:
            raise ValueError('Stale context revision')
        direct[provider] = seal_id
        bindings = closure(campaign.seals, direct, ws.theory_id)
        temp = ws.root / 'contexts' / uuid4().hex
        target = temp.parent / str(expected + 1)
        try:
            with isolated_checker(campaign, temp, ws.package) as checker:
                checker.generated_dir.mkdir(parents=True, exist_ok=True)
                for b in bindings:
                    path = checker.generated_dir / (b['checkpoint'] + '.thy')
                    path.write_text(campaign.seals[b['theory']]['seal_evidence']['source_text'])
                checker.previous_theories = [b['checkpoint'] for b in bindings]
                checker.direct_provider_theories = [b['checkpoint'] for b in bindings if b['direct']]
                if progress:
                    progress('building')
                built = checker.build_generated_session(checker.provider_closure)
                if built['verdict'] != 'green':
                    raise RuntimeError(built.get('diagnostic', 'Provider build failed'))
                if progress:
                    progress('reverifying')
                state, evidence = reverify(ws, old, checker, bindings, temp / 'checks')
            with ws._lock:
                ws._assert_current(epoch)
                if ws.journal.replay_snapshot()['commit_id'] != snap['commit_id']:
                    raise ValueError('Stale import snapshot')
                if progress:
                    progress('committing')
                source = (ws.doc_dir / 'draft.thy').read_text()
                old_header = header(ws.theory_id, old['context_imports'], package=ws.package)
                draft = header(ws.theory_id, state['context_imports'], package=ws.package) + source[len(old_header):]
                parse(draft, ws.package, state['context_imports'])
                meta = deepcopy(ws.meta)
                if meta.get('pending_import'):
                    meta['pending_import']['result']['stage'] = 'committed'
                rebuild_consumption(meta, state, evidence['rechecks'])
                meta['cost_ledger']['native_checks'] += len(evidence['rechecks']) + 2
                evidence.update(reason=reason, previous_head=snap['commit_id'])
                if target.exists():
                    raise ValueError('Import context already exists')
                validate_context(temp, state)
                campaign.journal.commit([dict(package=ws.package, state=state, event='import_revision',
                                              staged_context=temp.name,
                                              evidence=evidence, parent=snap['commit_id'], draft=draft,
                                              meta=meta)], campaign.workspaces)
                activate(ws, state)
                head = ws.journal.replay_snapshot()
            from regen.management.storage import reclaim
            reclaim(campaign, ws, expected)
            ref = dict(acceptance_dir=str(ws.journal.directory), sequence=len(head['records']),
                       commit_id=head['commit_id'])
            campaign.deliver_library(ws, lambda: campaign.library.index_import_revision(ref))
            return dict(status='imported', context_revision=expected + 1, committed_imports=state['context_imports'],
                        provider_bindings=bindings, source_sha256=ws.summary_view()['source_sha256'])
        finally:
            if temp.exists() and not ws._recovery_required:
                shutil.rmtree(temp)
