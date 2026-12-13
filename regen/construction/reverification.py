"""Replay the same proof bodies under a new, explicitly bound Isabelle context."""
from copy import deepcopy

from regen.checker._runtime_io import digest
from regen.construction.declaration_index import initial_index
from regen.construction.document import candidate, render, validate_document_commit
from regen.construction.independent_checks import run_independent_checks
from regen.infrastructure.incremental_log import read_artifact


def accepted_receipts(ws):
    receipts = {}
    for path in sorted((ws.journal.directory / 'commits').glob('*.json')):
        row = read_artifact(path)
        ev = row['evidence']
        if row['event'] == 'document':
            receipts[ev['committed_entry_id']] = ev
        elif row['event'] == 'import_revision':
            receipts = ev.get('rechecks', {})
    return receipts


def propositions(ev, name):
    thms = ev['check']['fact_signatures'][name]['thms']
    if not thms:
        raise ValueError('Empty proposition signature')
    return [t['prop_digest'] for t in thms]


def baseline(package, old, imports, bindings):
    return dict(status='generating', reason='', proofs={}, accepted_order=[],
                graph=initial_index(package, run_id=old['graph']['run_id']),
                context_imports=imports, context_provider_bindings=bindings,
                context_revision=old['context_revision'] + 1)


def validate_revision(old, new, evidence):
    package = evidence['package_snapshot']
    bindings = new['context_provider_bindings']
    imports = ['Generated_Refine.' + b['checkpoint'] for b in bindings if b['direct']]
    if (imports != new['context_imports'] or new['context_revision'] != old['context_revision'] + 1
            or set(evidence['rechecks']) != set(old['proofs'])
            or set(evidence['previous_revisions']) != set(old['proofs'])
            or evidence['declarations']['verdict'] != 'green'):
        raise ValueError('Invalid recheck context or coverage')
    current = baseline(package, old, imports, bindings)
    names = {n['id']: n['name'] for n in old['graph']['nodes']}
    for key in old['accepted_order']:
        ev = evidence['rechecks'][key]
        state = candidate(package, current, ev['document_source'], imports)
        validate_document_commit(package, current, state, ev)
        if (state['accepted_order'] != current['accepted_order'] + [key]
                or state['proofs'][key] != old['proofs'][key]
                or ev['previous_props'] != propositions(ev, names[key])
                or ev['proof_revision_id'] != revision_id(key, state, ev)):
            raise ValueError('Recheck changed accepted proposition or proof')
        current = state
    if current['graph'] != new['graph'] or current['proofs'] != new['proofs']:
        raise ValueError('Rechecked graph differs from committed graph')


def revision_id(key, state, ev):
    return 'proof-rev:' + digest([state['graph']['theory'], key, state['context_revision'],
                                  state['proofs'][key], ev['check']['audit_sha256']])[:20]


def reverify(ws, old, checker, bindings, directory):
    imports = checker.imports()
    initial = baseline(ws.package, old, imports, bindings)
    declarations = checker.check_declarations(initial['graph'])
    if declarations['verdict'] != 'green':
        raise ValueError('Declaration preflight failed: ' + declarations.get('diagnostic', ''))
    previous = accepted_receipts(ws)
    receipts = {}
    final = initial

    def accept(*, entry_id, entry_node, new_state, evidence, **kwargs):
        nonlocal final
        rev = revision_id(entry_id, new_state, evidence)
        prior = previous[entry_id]
        props = propositions(prior, entry_node['name'])
        if props != propositions(evidence, entry_node['name']):
            raise ValueError('Proposition changed during import: ' + entry_id)
        receipts[entry_id] = dict(evidence, previous_props=props, proof_revision_id=rev,
                                  helper_lineage=prior.get('helper_lineage'),
                                  intended_consumers=prior.get('intended_consumers', []))
        final = new_state
        return new_state, rev

    result = run_independent_checks(ws.package, initial, render(ws.package, old, imports),
                                    checker, directory, commit_entry=accept)
    if result['new_green'] != old['accepted_order']:
        raise ValueError('Import recheck failed: ' + str(result['entry_results'])[:1500])
    evidence = dict(rechecks=receipts, package_snapshot=deepcopy(ws.package),
                    previous_revisions=deepcopy(ws.meta['accepted_revisions']), declarations=declarations)
    validate_revision(old, final, evidence)
    return final, evidence
