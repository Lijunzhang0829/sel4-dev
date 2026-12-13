"""Helper development intent, generalization lineage, and kernel dependency consumption ledger.

Separates three distinct outcomes:
1. Development intent (`intended_consumers`): declared when a helper is created.
2. Helper Local GREEN: helper passes native check and enters local trusted prefix.
3. Actual consumption (`actual_consumptions`): certified solely by Isabelle's
   `Thm_Deps.thm_deps` in an accepted consumer's v3 native audit receipt.
   Textual mentions in proof scripts never count as actual consumption, and
   `Thm_Deps.thm_deps` stops at direct named theorems (`B -> K -> H` records
   `B -> K` on B's receipt, never falsely counting `B -> H`).
"""
from copy import deepcopy


def empty_ledger():
    return {
        'helpers': {},
        'actual_consumptions': [],
        'processed_receipts': [],
    }


def register_helper_intent(ledger, *, helper_id, name, statement, intended_consumers,
                           ownership_revision, generalized_from=None):
    """Register or update an unaccepted helper's development intent."""
    existing = ledger['helpers'].get(helper_id)
    if existing and existing.get('accepted_revision_id'):
        # Once accepted as Local GREEN, helper identity and initial intent stay immutable.
        return
    ledger['helpers'][helper_id] = {
        'helper_id': helper_id,
        'name': name,
        'statement': statement,
        'intended_consumers': list(dict.fromkeys(intended_consumers)),
        'ownership_revision': ownership_revision,
        'is_generalized': bool(generalized_from),
        'generalized_from': deepcopy(generalized_from),
        'accepted_revision_id': None,
        'verified_generalization': False,
    }


def mark_helper_accepted(ledger, *, helper_id, name, statement, proof_revision_id):
    """Record Local GREEN acceptance of a helper."""
    entry = ledger['helpers'].get(helper_id)
    if entry is None:
        entry = {
            'helper_id': helper_id,
            'name': name,
            'statement': statement,
            'intended_consumers': [],
            'ownership_revision': 0,
            'is_generalized': False,
            'generalized_from': None,
            'accepted_revision_id': proof_revision_id,
            'verified_generalization': False,
        }
        ledger['helpers'][helper_id] = entry
    else:
        entry['name'] = name
        entry['statement'] = statement
        entry['accepted_revision_id'] = proof_revision_id


def record_accepted_dependencies(ledger, *, theory_label, consumer_id, consumer_name,
                                 consumer_revision_id, nodes_by_id, accepted_revisions,
                                 check_result):
    """Ingest per-target v3 native dependency evidence for one accepted entry.

    Idempotent on `(consumer_id, consumer_revision_id)`: re-reading or re-delivering
    the same receipt never increments consumption counts.
    """
    receipt_key = f'{consumer_id}:{consumer_revision_id}'
    if receipt_key in ledger['processed_receipts']:
        return {'status': 'duplicate_ignored', 'new_edges': []}

    dep_status = check_result.get('dependency_status', 'uncollected')
    fact_deps = check_result.get('fact_dependencies') or {}
    target_audit = fact_deps.get(consumer_name)

    if dep_status != 'audited' or target_audit is None:
        ledger['processed_receipts'].append(receipt_key)
        return {'status': 'uncollected', 'new_edges': []}

    # Map qualified/exported helper names in this theory to (helper_id, helper_revision_id)
    helpers_by_qualified = {}
    for nid, node in nodes_by_id.items():
        if nid == consumer_id or node.get('role') == 'contract':
            continue
        h_rev = accepted_revisions.get(nid)
        if not h_rev:
            continue
        h_name = node['name']
        helpers_by_qualified[f'{theory_label}.{h_name}'] = (nid, h_rev)

    existing_keys = {
        (row['consumer_id'], row['consumer_revision_id'], row['helper_id'], row['helper_revision_id'])
        for row in ledger['actual_consumptions']
    }
    new_edges = []
    for dep in target_audit.get('dependencies') or ():
        cname = dep.get('canonical_name', '')
        match = helpers_by_qualified.get(cname)
        if match is None:
            # Also handle locale-qualified exports within the same generated theory
            # (`Generated_01.loc.H` where suffix matches `.H` uniquely in this theory)
            candidates = [
                (nid, h_rev)
                for qname, (nid, h_rev) in helpers_by_qualified.items()
                if cname.startswith(theory_label + '.') and cname.endswith('.' + nodes_by_id[nid]['name'])
            ]
            if len(candidates) == 1:
                match = candidates[0]
        if match is None:
            continue
        helper_id, helper_rev = match
        edge_key = (consumer_id, consumer_revision_id, helper_id, helper_rev)
        if edge_key in existing_keys:
            continue
        existing_keys.add(edge_key)
        edge = {
            'consumer_id': consumer_id,
            'consumer_name': consumer_name,
            'consumer_revision_id': consumer_revision_id,
            'helper_id': helper_id,
            'helper_name': nodes_by_id[helper_id]['name'],
            'helper_revision_id': helper_rev,
            'canonical_dep': cname,
            'fact_index': dep.get('fact_index', 0),
        }
        ledger['actual_consumptions'].append(edge)
        new_edges.append(edge)
        h_meta = ledger['helpers'].get(helper_id)
        if h_meta and h_meta.get('is_generalized') and h_meta.get('accepted_revision_id') == helper_rev:
            h_meta['verified_generalization'] = True

    ledger['processed_receipts'].append(receipt_key)
    return {
        'status': target_audit.get('status', 'audited_empty'),
        'new_edges': new_edges,
    }


def consumption_report(ledger):
    """Build a structured report separating development intent from actual kernel consumption."""
    intents = []
    for hid, meta in sorted(ledger['helpers'].items()):
        for spec_id in meta.get('intended_consumers', ()):
            intents.append({'consumer_id': spec_id, 'helper_id': hid, 'helper_name': meta['name']})

    by_helper = {}
    for edge in ledger['actual_consumptions']:
        by_helper.setdefault(edge['helper_id'], []).append(edge['consumer_id'])

    helpers_summary = {}
    for hid, meta in sorted(ledger['helpers'].items()):
        actual = list(dict.fromkeys(by_helper.get(hid, ())))
        helpers_summary[hid] = {
            'helper_id': hid,
            'name': meta['name'],
            'intended_consumers': list(meta.get('intended_consumers', ())),
            'actual_consumers': actual,
            'actual_use_count': len(by_helper.get(hid, ())),
            'accepted_revision_id': meta.get('accepted_revision_id'),
            'is_generalized': meta.get('is_generalized', False),
            'generalized_from': deepcopy(meta.get('generalized_from')),
            'verified_generalization': bool(meta.get('is_generalized') and actual),
        }

    return {
        'intended_edges': intents,
        'actual_edges': [
            {'consumer_id': e['consumer_id'], 'helper_id': e['helper_id'],
             'consumer_revision_id': e['consumer_revision_id'],
             'helper_revision_id': e['helper_revision_id']}
            for e in ledger['actual_consumptions']
        ],
        'helpers': helpers_summary,
    }
