from regen.checker._runtime_io import durable
from regen.planning.schema import build_bundle


def bundle(root, goals, statements=None):
    plan = root / 'bundle'
    contracts, theories = [], []
    for name, keys in goals.items():
        theories.append(dict(name=name, contract_ids=keys, rationale='shared context',
                             suggested_imports=[t for t in goals if t != name]))
        for key in keys:
            contracts.append(dict(contract_id=key, name=key, exact_statement=(statements or {}).get(key, f'lemma {key}: "True"'),
                                  contract_owned_context=[]))
    for rel, data in build_bundle({'contracts': contracts, 'planning_input_id': 'fixture'},
                                  {'theories': theories}, base_import='Semantic_Base.Semantic_Root').items():
        durable(plan / rel, data)
    return plan


def call(agent, action, **params):
    reply = agent.handle(dict(action=action, params=params))
    if not reply['ok']:
        raise AssertionError(reply)
    return reply['data']


def prove(h, key, body='by simp', entries=None):
    call(h, 'edit_proof', entry_id=key, proof_body=body, base_sha256=h.workspace.current_draft_sha256())
    ids = entries or [key]
    task = call(h, 'submit_check', entry_ids=ids)
    result = call(h, 'wait_check', task_id=task['task_id'])
    if result['new_green'] != ids:
        raise AssertionError(result)


def seal(campaign, h):
    result = call(h, 'request_seal', source_sha256=h.workspace.current_draft_sha256())
    if result['status'] != 'sealing':
        raise AssertionError(result)
    campaign.finish(h)
    return campaign.jobs[h.workspace.theory_id].result(timeout=900)


def import_from(h, campaign, provider):
    return call(h, 'request_import', provider_theory=provider, seal_id=campaign.seals[provider]['seal_id'],
                expected_context_revision=h.workspace.summary_view()['context_revision'])
