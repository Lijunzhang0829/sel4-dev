"""Owner-independent contract presentation; source identity stays in the harness."""
from collections import defaultdict
from copy import deepcopy
import json
import re

from regen.preparation.refine_campaign import sha256_json

CONTRACT_FIELDS = (
    'name', 'kind', 'exact_statement', 'contract_owned_context',
    'contract_owned_attributes', 'contract_owned_attributes_raw',
    'definition_refs',
)


class OwnerBlindView:
    def __init__(self, source, *, visibility="owner-blind-v1"):
        if visibility not in {"owner-blind-v1", "source-theory-visible-v1"}:
            raise ValueError("unknown contract visibility")
        self.visibility = visibility
        self.source = source
        self.canonical_payload = deepcopy(source)
        self.to_original = {}
        self.to_public = {}
        by_semantics = defaultdict(list)
        core_fields = tuple(f for f in CONTRACT_FIELDS if f != 'definition_refs')
        for item in source['contracts']:
            core = {k: deepcopy(item[k]) for k in core_fields if k in item}
            public = {k: deepcopy(item[k]) for k in CONTRACT_FIELDS if k in item}
            by_semantics[sha256_json(core)].append((item['contract_id'], public))
        contracts = []
        for semantic_hash, items in sorted(by_semantics.items()):
            for index, (original, public) in enumerate(sorted(items, key=lambda x: x[0])):
                alias = 'contract:' + semantic_hash[:20] + (f':{index+1}' if len(items) > 1 else '')
                if alias in self.to_original:
                    raise ValueError('ambiguous public contract identifier')
                self.to_original[alias] = original
                self.to_public[original] = alias
                contracts.append({'contract_id': alias, **public})
        originals = {c['contract_id']: c for c in source['contracts']}
        if visibility == 'source-theory-visible-v1':
            for contract in contracts:
                contract['owner_theory'] = originals[self.to_original[contract['contract_id']]]['owner_theory']
        cards = [{k: deepcopy(contract[k]) for k in ('contract_id', 'name', 'owner_theory') if k in contract}
                 for contract in contracts]
        self.payload = {
            k: deepcopy(source[k])
            for k in ('schema_version', 'artifact_type', 'benchmark',
                      'context_profiles', 'parent_premises', 'planner_interfaces', 'planning_input_id')
            if k in source
        }
        self.payload.update(
            contract_visibility=visibility,
            contracts=contracts,
            contract_cards=cards,
            contract_relation_candidates=[],
        )
        self.canonical_payload['contract_relation_candidates'] = []
        self.canonical_payload['contract_cards'] = [
            {k: deepcopy(c[k]) for k in ('contract_id', 'name', 'owner_theory') if k in c}
            for c in source['contracts']
        ]
        self.public_contracts = {c['contract_id']: c for c in contracts}
        labels = {x['owner_theory'] for x in source['contracts'] if x.get('owner_theory')}
        target = source.get('benchmark', {}).get('target_session')
        labels.update(
            x['owner_theory'].rsplit('.', 1)[-1]
            for x in source['contracts']
            if x.get('owner_theory') and x['owner_theory'].rsplit('.', 1)[-1] != target
        )
        if labels:
            self._owner_pattern = re.compile(
                r'(?<![A-Za-z0-9_])(?:'
                + '|'.join(re.escape(v) for v in sorted(labels, key=len, reverse=True))
                + r')(?![A-Za-z0-9_])'
            )
        else:
            self._owner_pattern = re.compile(r'(?!)')
        self.assert_no_owner_disclosure(json.dumps(self.payload, ensure_ascii=False))

    def decode(self, value):
        if isinstance(value, str):
            return self.to_original.get(value, value)
        if isinstance(value, list):
            return [self.decode(v) for v in value]
        if isinstance(value, dict):
            return {k: self.decode(v) for k, v in value.items()}
        return value

    def assert_no_owner_disclosure(self, text):
        if (self.visibility == 'owner-blind-v1' and self._owner_pattern.search(text)) or any(
            old in text for old in self.to_public
        ):
            raise ValueError('original contract theory attribution detected in planner output boundary')


def short_view(source, *, visibility="owner-blind-v1"):
    view = OwnerBlindView(source, visibility=visibility)
    aliases = {c['contract_id']: f'C{i:04d}' for i, c in enumerate(view.payload['contracts'], 1)}

    def replace(v):
        if isinstance(v, str):
            return aliases.get(v, v)
        if isinstance(v, list):
            return [replace(x) for x in v]
        if isinstance(v, dict):
            return {k: replace(val) for k, val in v.items()}
        return v

    view.payload = replace(view.payload)
    view.to_original = {aliases[k]: v for k, v in view.to_original.items()}
    view.to_public = {v: k for k, v in view.to_original.items()}
    view.public_contracts = {c['contract_id']: c for c in view.payload['contracts']}
    return view
