"""Compact catalog builder, scope-opener validation, and paged/filtered views."""
from collections import Counter
from copy import deepcopy
import re

from regen.planning.definition_queries import (
    ISABELLE_KEYWORDS,
    extract_navigation_identifiers,
    known_definition_stems,
)

# Each element of contract_owned_context must open exactly one scope block
# closed by a single `end` in IsabelleChecker.wrap_context().
_SCOPE_OPENER = re.compile(r'^\s*(?:context|locale)\b[\s\S]*\bbegin\b')
_FORBIDDEN_STANDALONE = re.compile(r'^\s*(?:fixes|assumes|shows|notes|defines|constrains|end)\b')


def validate_context_openers(contracts):
    """Verify every contract_owned_context element obeys wrap_context's 1-block-per-item contract."""
    for contract in contracts:
        cid = contract.get('contract_id', '<unknown>')
        context = contract.get('contract_owned_context', [])
        if not isinstance(context, list):
            raise ValueError(
                f"Spec {cid} field contract_owned_context must be a list of scope-opening blocks"
            )
        for idx, element in enumerate(context):
            if not isinstance(element, str) or not element.strip():
                raise ValueError(
                    f"Spec {cid} contract_owned_context[{idx}] must be a nonempty scope-opening block"
                )
            # Strip Isabelle comments before checking balanced opener convention
            cleaned = re.sub(r'\(\*[\s\S]*?\*\)', ' ', element).strip()
            if _FORBIDDEN_STANDALONE.match(cleaned) or not _SCOPE_OPENER.match(cleaned):
                raise ValueError(
                    f"Spec {cid} contract_owned_context[{idx}] violates scope-opener convention "
                    f"(each element must open one complete `context/locale ... begin` block, "
                    f"not standalone fixes/assumes/end): {element!r}"
                )
            begins = len(re.findall(r'\bbegin\b', cleaned))
            ends = len(re.findall(r'\bend\b', cleaned))
            if begins - ends != 1:
                raise ValueError(
                    f"Spec {cid} contract_owned_context[{idx}] opens {begins - ends} net scopes "
                    f"(expected exactly 1 net open scope per array element): {element!r}"
                )


class CompactCatalog:
    """Compact navigation catalog over an OwnerBlindView payload."""

    def __init__(self, payload, *, premise_database=None):
        contracts = payload['contracts']
        validate_context_openers(contracts)

        # Map identical ordered context tuples to short context IDs (CTX_00 for empty).
        self.contexts = {'CTX_00': []}
        context_to_id = {(): 'CTX_00'}
        for contract in contracts:
            ctx = tuple(contract.get('contract_owned_context', []))
            if ctx not in context_to_id:
                cid = f'CTX_{len(context_to_id):02d}'
                context_to_id[ctx] = cid
                self.contexts[cid] = list(ctx)

        recognized = known_definition_stems(premise_database) if premise_database else set()
        doc_freq = Counter()
        for contract in contracts:
            text = re.sub(r'\\<[^>]+>', ' ', contract.get('exact_statement', ''))
            words = {
                tok for tok in re.findall(r"[A-Za-z][A-Za-z0-9_']*", text)
                if len(tok) > 2 and tok not in ISABELLE_KEYWORDS and tok != contract.get('name')
            }
            doc_freq.update(words)

        self.cards = []
        self.by_id = {}
        total = len(contracts)
        for contract in contracts:
            ctx_tuple = tuple(contract.get('contract_owned_context', []))
            nav = extract_navigation_identifiers(
                contract,
                recognized_stems=recognized,
                doc_freq=doc_freq,
                total_contracts=total,
            )
            card = {
                'contract_id': contract['contract_id'],
                'name': contract['name'],
                'context_id': context_to_id[ctx_tuple],
                'identifiers': nav,
            }
            if 'owner_theory' in contract:
                card['owner_theory'] = contract['owner_theory']
            self.cards.append(card)
            self.by_id[card['contract_id']] = card

    def summary_metadata(self):
        counts = Counter(c['context_id'] for c in self.cards)
        return {
            'total_contracts': len(self.cards),
            'contexts': {
                cid: {'line_count': len(lines), 'contract_count': counts[cid], 'preview': lines[:1]}
                for cid, lines in self.contexts.items()
                if counts[cid] > 0 or cid == 'CTX_00'
            },
            'notice': (
                'context_id groups identical ordered contract_owned_context strings '
                '(textual identity only, not a claim of semantic equivalence). '
                'identifiers are lexical navigation aids, not a certified call graph.'
            ),
        }

    def expand_contexts(self, context_ids=None):
        keys = list(self.contexts) if not context_ids else context_ids
        unknown = [k for k in keys if k not in self.contexts]
        if unknown:
            raise ValueError('Unknown context_id: ' + ', '.join(unknown))
        return {k: deepcopy(self.contexts[k]) for k in keys}

    def query(self, *, offset=0, limit=24, context_id=None, identifier=None,
              assigned_ids=None, unassigned_only=False):
        if unassigned_only and assigned_ids is None:
            raise ValueError('unassigned filter requires a live draft proposal')
        needle = identifier.strip().lower() if isinstance(identifier, str) and identifier.strip() else None
        if context_id is not None and context_id not in self.contexts:
            raise ValueError(f'Unknown context_id: {context_id}')

        matched = []
        for card in self.cards:
            if unassigned_only and card['contract_id'] in assigned_ids:
                continue
            if context_id is not None and card['context_id'] != context_id:
                continue
            if needle is not None:
                hay = [card['name'].lower(), *(tok.lower() for tok in card['identifiers'])]
                if not any(needle in item for item in hay):
                    continue
            row = deepcopy(card)
            if assigned_ids is not None:
                row['assigned'] = card['contract_id'] in assigned_ids
            matched.append(row)

        page = matched[offset:offset + limit]
        next_offset = offset + limit if offset + limit < len(matched) else None
        return {
            'total_matching': len(matched),
            'offset': offset,
            'limit': limit,
            'next_offset': next_offset,
            'records': page,
        }
