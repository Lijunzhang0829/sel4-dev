"""Managed Isabelle source document with atomic Spec status & helper intent rules."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from regen.checker._runtime_io import digest, durable
from regen.checker.proof_batches import _binding, _safe_text, check_batch, validate_batch_commit
from regen.construction.async_document import document_root
from regen.construction.declaration_index import DECLARATION, build_index, index_payload_sha256

START = '(* REGEN-BEGIN '
PROOF = '(* REGEN-PROOF *)'
END = '(* REGEN-END *)'


class DocumentEditError(ValueError):
    """A rejected edit with JSON-safe details; the saved draft is unchanged."""

    def __init__(self, message, *, code, **details):
        super().__init__(message)
        self.code = code
        self.details = {'code': code, **details}


def source_hash(source: str) -> str:
    return hashlib.sha256(source.encode('utf-8')).hexdigest()


def _preamble_text(package) -> str:
    preamble = package.get('preamble', 'unbundle l4v_word_context')
    return (preamble.strip() + '\n\n') if isinstance(preamble, str) and preamble.strip() else ''


def header(theory, imports, *, package=None):
    pre = _preamble_text(package or {})
    return (
        'theory ' + theory + '\n'
        'imports ' + ' '.join(json.dumps(x) for x in imports) + '\n'
        'begin\n\n' + pre
    )


def _import_names(imports):
    if (not isinstance(imports, list) or not imports
            or any(not isinstance(name, str) or not re.fullmatch(
                r"[A-Za-z][A-Za-z0-9_'-]*(?:\.[A-Za-z][A-Za-z0-9_'-]*)*", name)
                for name in imports)
            or len(set(imports)) != len(imports)):
        raise ValueError('imports must be a nonempty list of unique theory names')
    return list(imports)


def block(entry, proof=None):
    meta = {k: deepcopy(entry[k]) for k in ('id', 'role', 'context')}
    prefix = ''.join(x + '\n' for x in meta['context'])
    suffix = '\nend' * len(meta['context'])
    return (
        START + json.dumps(meta, ensure_ascii=False) + ' *)\n'
        + prefix + entry['statement'] + '\n'
        + PROOF + '\n'
        + (proof if proof is not None else 'oops')
        + suffix + '\n'
        + END + '\n\n'
    )


def render(package, state, imports):
    entries = {n['id']: n for n in state['graph']['nodes']}
    order = state['graph'].get('document_order') or [
        *state['accepted_order'],
        *(k for k in state['graph']['execution_order'] if k not in state['accepted_order']),
    ]
    return (
        header(package['theory'], imports, package=package)
        + ''.join(block(entries[k], state['proofs'].get(k)) for k in order)
        + 'end\n'
    )


def parse(source, package, imports, *, locations=None):
    expected_header = header(package['theory'], imports, package=package)
    if not isinstance(source, str) or not source.startswith(expected_header) or not source.endswith('end\n'):
        raise ValueError('preserve the theory header, planned imports, and final end')
    cursor = len(expected_header)
    body = source[cursor:-len('end\n')]
    fixed = {c['contract_id']: c for c in package['contracts']}
    contexts = {
        tuple(c.get('contract_owned_context', []))
        for c in [*package['contracts'], *package.get('support_contracts', [])]
    } | {()}
    entries, proofs, seen = [], {}, set()
    while body.strip():
        cursor += len(body) - len(body.lstrip('\n'))
        body = body.lstrip('\n')
        entry_start = cursor
        first, sep, rest = body.partition('\n')
        if not sep or not first.startswith(START) or not first.endswith(' *)'):
            raise ValueError('each declaration must have a REGEN-BEGIN identity marker')
        meta = json.loads(first[len(START):-3])
        if not isinstance(meta, dict) or set(meta) != {'id', 'role', 'context'}:
            raise ValueError('entry metadata is exactly id, role, context')
        key, role, context = meta['id'], meta['role'], meta['context']
        if not isinstance(key, str) or not key or key in seen or role not in ('contract', 'helper', 'theorem'):
            raise ValueError('entries need unique nonempty IDs and contract/helper/theorem roles')
        if not isinstance(context, list) or any(not isinstance(x, str) for x in context) or tuple(context) not in contexts:
            raise ValueError('entry context must be an available fixed/support context')
        seen.add(key)
        rest_start = cursor + len(first) + 1
        chunk, sep, body = rest.partition('\n' + END + '\n')
        if not sep:
            raise ValueError('entry lacks REGEN-END')
        cursor = rest_start + len(chunk) + len('\n' + END + '\n')
        declaration, sep, proof = chunk.partition('\n' + PROOF + '\n')
        prefix, suffix = ''.join(x + '\n' for x in context), '\nend' * len(context)
        if not sep or not declaration.startswith(prefix) or (suffix and not proof.endswith(suffix)):
            raise ValueError('preserve proof marker and entry context boundaries')
        statement = declaration[len(prefix):]
        if suffix:
            proof = proof[:-len(suffix)]
        proof_start = rest_start + len(declaration) + len('\n' + PROOF + '\n')
        match = DECLARATION.match(statement)
        if not match:
            raise ValueError('entry must contain one named lemma/theorem declaration')
        if role == 'contract':
            c = fixed.get(key)
            if c is None or statement != c['exact_statement'] or context != c.get('contract_owned_context', []):
                raise ValueError('fixed contract statement/context cannot change')
        elif key in fixed:
            raise ValueError('fixed contract cannot become an auxiliary')
        _safe_text(statement, statement=True)
        entry = dict(meta, name=match[1], statement=statement)
        entries.append(entry)
        if proof.strip() != 'oops':
            if not proof.strip():
                raise ValueError('use oops for an open proof slot')
            _safe_text(proof)
            proofs[key] = proof
        if locations is not None:
            locations[key] = {
                'entry_start': entry_start,
                'entry_end': cursor,
                'proof_start': proof_start,
                'proof_end': proof_start + len(proof),
            }
    if {n['id'] for n in entries if n['role'] == 'contract'} != set(fixed):
        raise ValueError('document must contain every fixed contract exactly once')
    if len({n['name'] for n in entries}) != len(entries):
        raise ValueError('duplicate declaration name in document')
    return entries, proofs


def candidate(package, state, source, imports):
    entries, proofs = parse(source, package, imports)
    index = build_index(
        package,
        entries,
        run_id=state['graph']['run_id'],
        revision=state['graph']['revision'] + 1,
    )
    order = [n['id'] for n in entries if n['id'] in proofs]
    index.update(
        context_policy='committed-prefix-v1',
        accepted_order=order,
        initial_graph_owner='Theory Agent',
        runtime_graph_owner='Theory Agent',
        execution_mode='file-planner-batch-v1',
    )
    index['graph_payload_sha256'] = index_payload_sha256(index)
    result = deepcopy(state)
    result.update(
        graph=index,
        proofs=proofs,
        accepted_order=order,
        document_source_sha256=source_hash(source),
        document_imports=list(imports),
    )
    return result


def same_document_context(old, new):
    return (
        all(old.get(key) == new.get(key) for key in ('context_revision', 'context_imports'))
        and ('document_imports' not in old or old['document_imports'] == new.get('document_imports'))
    )


def baseline(old, new):
    if not same_document_context(old, new):
        fresh = deepcopy(old)
        fresh['proofs'] = {}
        fresh['accepted_order'] = []
        fresh['graph']['accepted_order'] = []
        fresh['graph']['graph_payload_sha256'] = index_payload_sha256(fresh['graph'])
        return fresh, 'full'
    before = {n['id']: n for n in old['graph']['nodes']}
    after = {n['id']: n for n in new['graph']['nodes']}
    try:
        if any(
            k not in after or any(before[k].get(f) != after[k].get(f) for f in ('id', 'name', 'role', 'statement', 'context'))
            for k in old['proofs']
        ):
            raise ValueError('changed accepted declaration')
        if (new['accepted_order'][:len(old['accepted_order'])] != old['accepted_order']
                or any(new['proofs'].get(k) != v for k, v in old['proofs'].items())):
            raise ValueError('changed accepted source')
        return old, 'append'
    except ValueError:
        prefix = []
        for left, right in zip(old['accepted_order'], new['accepted_order']):
            if (left != right or left not in after
                    or any(before[left].get(f) != after[left].get(f)
                           for f in ('id', 'name', 'role', 'statement', 'context'))
                    or old['proofs'][left] != new['proofs'][left]):
                break
            prefix.append(left)
        fresh = deepcopy(old)
        fresh['proofs'] = {key: old['proofs'][key] for key in prefix}
        fresh['accepted_order'] = prefix
        fresh['graph']['accepted_order'] = prefix
        fresh['graph']['graph_payload_sha256'] = index_payload_sha256(fresh['graph'])
        return fresh, ('suffix' if prefix else 'full')


def selected_source(package, state, source, imports, entry_ids=None):
    if entry_ids is None:
        return source
    entries, proofs = parse(source, package, imports)
    if (not isinstance(entry_ids, list) or not entry_ids
            or any(not isinstance(key, str) or not key for key in entry_ids)
            or len(set(entry_ids)) != len(entry_ids)):
        raise ValueError('entry_ids must be a nonempty unique list of proof IDs')
    if set(entry_ids) - set(proofs):
        raise ValueError('selected entries must have proof bodies in the draft')
    if set(state['proofs']) - set(proofs):
        raise ValueError('targeted checks must retain every accepted proof')
    keep = set(entry_ids) | set(state['proofs'])
    existing = {n['id']: n for n in state['graph']['nodes']}
    projected = []
    for node in entries:
        key = node['id']
        if node['role'] != 'contract' and key not in keep:
            if key not in existing:
                continue
            node = existing[key]
        projected.append(block(node, proofs.get(key) if key in keep else None))
    return header(package['theory'], imports, package=package) + ''.join(projected) + 'end\n'


def check_document(checker, old, new, source):
    if 'document_imports' in new and new['document_imports'] != checker.imports():
        raise ValueError('document imports differ from the active checker context')
    base, mode = baseline(old, new)
    evidence = check_batch(checker, base, new)
    evidence.update(
        document_source=source,
        document_source_sha256=source_hash(source),
        document_old_binding=_binding(old),
        document_check_mode=mode,
        document_incremental_policy='longest-prefix-v1',
    )
    return evidence


def validate_document_commit(package, old, new, evidence):
    source = evidence.get('document_source')
    if old is None or not isinstance(source, str) or evidence.get('document_old_binding') != _binding(old):
        raise ValueError('document evidence has no matching accepted base')
    if evidence.get('document_publication_policy') == 'preserve-accepted-ids-v1':
        if set(old['proofs']) - set(new['proofs']):
            raise ValueError('diagnostic draft cannot remove accepted proofs')
    expected = candidate(package, old, source, evidence['imports'])
    if (('document_imports' in new and new['document_imports'] != evidence['imports'])
            or any(new.get(key) != old.get(key) for key in ('context_revision', 'context_imports'))):
        raise ValueError('document commit cannot change its bound imports context')
    if (_binding(expected) != _binding(new)
            or new.get('document_source_sha256') != source_hash(source)
            or evidence.get('document_source_sha256') != source_hash(source)):
        raise ValueError('document evidence differs from exact source')
    base, mode = baseline(old, new)
    if evidence.get('document_check_mode') != mode:
        raise ValueError('document recheck scope mismatch')
    validate_batch_commit(base, new, evidence)


class DocumentStore:
    """Controlled .thy document store with CAS hashes and accepted-entry immutability."""

    def __init__(self, directory, package, state, imports):
        self.root = document_root(directory)
        self.package = package
        self.checked_imports = _import_names(list(imports))
        self.state = state
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / 'draft.thy'
        if not self.path.exists():
            self._write(render(package, state, self.checked_imports), {'origin': 'accepted-state'})

    @property
    def imports(self):
        return list(self.checked_imports)

    def read(self):
        source = self.path.read_text(encoding='utf-8')
        entries, proofs = parse(source, self.package, self.checked_imports)
        return {
            'source': source,
            'source_sha256': source_hash(source),
            'entries': entries,
            'proofs': proofs,
            'checked_imports': list(self.checked_imports),
            'open_ids': [n['id'] for n in entries if n['id'] not in proofs],
        }

    def checked_source(self, expected_sha256=None):
        source = self.path.read_text(encoding='utf-8')
        sha = source_hash(source)
        if expected_sha256 is not None and expected_sha256 != sha:
            raise DocumentEditError(
                'stale document hash for check request',
                code='stale_document',
                current_sha256=sha,
                expected_hash=expected_sha256,
            )
        parse(source, self.package, self.checked_imports)
        return source

    def _entry(self, source, entry_id):
        locations = {}
        entries, proofs = parse(source, self.package, self.checked_imports, locations=locations)
        if not isinstance(entry_id, str) or entry_id not in locations:
            raise DocumentEditError(
                'unknown document entry',
                code='unknown_entry',
                current_sha256=source_hash(source),
                entry_id=entry_id,
            )
        entry = next(e for e in entries if e['id'] == entry_id)
        return entry, locations[entry_id], proofs

    def read_entry(self, entry_id):
        source = self.path.read_text(encoding='utf-8')
        entry, location, proofs = self._entry(source, entry_id)
        proof = source[location['proof_start']:location['proof_end']]
        sha = source_hash(source)
        return {
            'entry_id': entry_id,
            'name': entry['name'],
            'role': entry['role'],
            'statement': entry['statement'],
            'context': entry['context'],
            'proof_body': proof,
            'source_sha256': sha,
            'open_proof_slot': entry_id not in proofs,
            'accepted': entry_id in self.state['proofs'],
        }

    def _assert_accepted_unchanged(self, entries, proofs):
        accepted_nodes = {n['id']: n for n in self.state['graph']['nodes']}
        after_nodes = {n['id']: n for n in entries}
        for acc_id, acc_proof in self.state['proofs'].items():
            if acc_id not in after_nodes or proofs.get(acc_id) != acc_proof:
                raise DocumentEditError(
                    f'already accepted GREEN entry cannot be modified or removed: {acc_id}',
                    code='accepted_entry_immutable',
                    entry_id=acc_id,
                )
            for field in ('name', 'role', 'statement', 'context'):
                if after_nodes[acc_id].get(field) != accepted_nodes[acc_id].get(field):
                    raise DocumentEditError(
                        f'already accepted GREEN declaration cannot change: {acc_id}',
                        code='accepted_entry_immutable',
                        entry_id=acc_id,
                    )

    def _write(self, source, origin):
        sha = source_hash(source)
        durable(self.root / 'versions' / sha / 'source.json', {'source': source}, immutable=True)
        durable(self.root / 'last-edit.json', {'source_sha256': sha, **origin})
        temp = self.path.with_suffix('.tmp')
        temp.write_text(source, encoding='utf-8')
        temp.replace(self.path)
        return sha

    def edit_proofs(self, edits, *, base_sha256, origin):
        """Atomically validate and apply 1..N proof body edits against base_sha256."""
        current_source = self.path.read_text(encoding='utf-8')
        current_sha = source_hash(current_source)
        if base_sha256 != current_sha:
            raise DocumentEditError(
                'stale document base_sha256',
                code='stale_document',
                current_sha256=current_sha,
                expected_hash=base_sha256,
            )
        if not isinstance(edits, list) or not edits:
            raise ValueError('edits must be a nonempty list')
        locations = {}
        parse(current_source, self.package, self.checked_imports, locations=locations)
        spans = []
        seen = set()
        for item in edits:
            if not isinstance(item, dict) or not {'entry_id', 'proof_body'} <= set(item):
                raise ValueError('each proof edit requires entry_id and proof_body')
            eid = item['entry_id']
            body = item['proof_body']
            if eid in seen:
                raise ValueError(f'duplicate entry_id in edit_proofs: {eid}')
            seen.add(eid)
            if eid not in locations:
                raise DocumentEditError('unknown entry_id', code='unknown_entry', entry_id=eid)
            if eid in self.state['proofs']:
                raise DocumentEditError(
                    f'accepted GREEN proof cannot be rewritten: {eid}',
                    code='accepted_entry_immutable',
                    entry_id=eid,
                )
            if not isinstance(body, str) or not body.strip():
                raise ValueError('proof_body must be a nonempty string (use oops for open slot)')
            if body.strip() != 'oops':
                _safe_text(body)
            loc = locations[eid]
            spans.append((loc['proof_start'], loc['proof_end'], eid, body.strip()))

        # Apply in reverse offset order so earlier character positions stay exact
        updated = current_source
        for start, end, _, body in sorted(spans, key=lambda x: x[0], reverse=True):
            updated = updated[:start] + body + updated[end:]

        entries, proofs = parse(updated, self.package, self.checked_imports)
        self._assert_accepted_unchanged(entries, proofs)
        new_sha = self._write(updated, origin)
        touched_non_oops = [eid for _, _, eid, body in spans if body != 'oops']
        return {
            'source_sha256': new_sha,
            'edited_entry_ids': [eid for _, _, eid, _ in spans],
            'active_proof_entry_ids': touched_non_oops,
            'entries': entries,
            'proofs': proofs,
        }

    def add_or_update_helper(self, *, helper_id, statement, context=None, proof_body='oops',
                             before_entry_id=None, base_sha256, origin):
        """Insert a new helper declaration (or update an unaccepted helper) in draft.thy."""
        current_source = self.path.read_text(encoding='utf-8')
        current_sha = source_hash(current_source)
        if base_sha256 != current_sha:
            raise DocumentEditError(
                'stale document base_sha256',
                code='stale_document',
                current_sha256=current_sha,
                expected_hash=base_sha256,
            )
        if helper_id in self.state['proofs']:
            raise DocumentEditError(
                f'accepted GREEN helper is immutable: {helper_id}',
                code='accepted_entry_immutable',
                entry_id=helper_id,
            )
        context = list(context or [])
        match = DECLARATION.match(statement or '')
        if not match:
            raise ValueError('helper statement must start with lemma/theorem/corollary/proposition <name>')
        _safe_text(statement, statement=True)
        if proof_body.strip() != 'oops':
            _safe_text(proof_body)

        locations = {}
        entries, _ = parse(current_source, self.package, self.checked_imports, locations=locations)
        new_entry = {'id': helper_id, 'role': 'helper', 'context': context, 'statement': statement}
        rendered_block = block(new_entry, None if proof_body.strip() == 'oops' else proof_body.strip())

        if helper_id in locations:
            loc = locations[helper_id]
            updated = current_source[:loc['entry_start']] + rendered_block.rstrip('\n') + '\n' + current_source[loc['entry_end']:]
        elif before_entry_id is not None:
            if before_entry_id not in locations:
                raise DocumentEditError('unknown before_entry_id', code='unknown_entry', entry_id=before_entry_id)
            insert_at = locations[before_entry_id]['entry_start']
            updated = current_source[:insert_at] + rendered_block + current_source[insert_at:]
        else:
            # Default: insert before the first open contract (so all open contracts can reference it)
            first_open_contract = next(
                (e['id'] for e in entries if e['role'] == 'contract' and e['id'] not in self.state['proofs']),
                None,
            )
            if first_open_contract is not None:
                insert_at = locations[first_open_contract]['entry_start']
                updated = current_source[:insert_at] + rendered_block + current_source[insert_at:]
            else:
                updated = current_source[:-len('end\n')] + rendered_block + 'end\n'

        after_entries, after_proofs = parse(updated, self.package, self.checked_imports)
        self._assert_accepted_unchanged(after_entries, after_proofs)
        new_sha = self._write(updated, origin)
        return {
            'source_sha256': new_sha,
            'helper_id': helper_id,
            'helper_name': match[1],
            'entries': after_entries,
            'proofs': after_proofs,
        }
