"""A persistent, managed Isabelle source document; no model-authored proof DAG.

Markers bind fixed goals to their original declarations. oops denotes an open slot
and is never rendered as a premise by the proof checker. Source order is textual
availability, not a claimed mathematical dependency. Drafts and accepted versions
have separate authority.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from regen.execution.proof_commits import digest, durable
from regen.planning.declaration_index import DECLARATION, build_index, index_payload_sha256

START = '(* REGEN-BEGIN '
PROOF = '(* REGEN-PROOF *)'
END = '(* REGEN-END *)'


class DocumentEditError(ValueError):
    """A rejected edit with JSON-safe details; the saved draft is unchanged."""

    def __init__(self, message, *, code, **details):
        super().__init__(message)
        self.code = code
        self.details = {'code': code, **details}


def source_hash(source):
    return hashlib.sha256(source.encode()).hexdigest()


def header(theory, imports):
    return 'theory '+theory+'\nimports '+' '.join(json.dumps(x) for x in imports)+'\nbegin\n\nunbundle l4v_word_context\n\n'


def _import_names(imports):
    if (not isinstance(imports, list) or not imports
            or any(not isinstance(name, str) or not re.fullmatch(
                r"[A-Za-z][A-Za-z0-9_'-]*(?:\.[A-Za-z][A-Za-z0-9_'-]*)*", name)
                for name in imports)
            or len(set(imports)) != len(imports)):
        raise ValueError('imports must be a nonempty list of unique theory names')
    return list(imports)


def source_imports(source, theory):
    """Read only the harness's canonical header, never arbitrary Isar commands."""
    prefix = 'theory '+theory+'\nimports '
    if not isinstance(source, str) or not source.startswith(prefix):
        raise ValueError('preserve the theory name and canonical imports header')
    line, separator, _ = source[len(prefix):].partition('\n')
    if not separator:
        raise ValueError('incomplete theory imports header')
    decoder = json.JSONDecoder()
    names = []
    while line:
        try:
            name, end = decoder.raw_decode(line)
        except (ValueError, TypeError) as error:
            raise ValueError('imports header requires quoted theory names') from error
        names.append(name)
        line = line[end:]
        if line:
            if not line.startswith(' '):
                raise ValueError('imports header requires separated theory names')
            line = line[1:]
    names = _import_names(names)
    if not source.startswith(header(theory, names)):
        raise ValueError('preserve the canonical imports header and context setup')
    return names


def block(entry, proof=None):
    meta = {k:deepcopy(entry[k]) for k in ('id','role','context')}
    prefix = ''.join(x+'\n' for x in meta['context'])
    suffix = '\nend'*len(meta['context'])
    return (START+json.dumps(meta,ensure_ascii=False)+' *)\n'+prefix+entry['statement']+'\n'+PROOF+'\n'
            +(proof if proof is not None else 'oops')+suffix+'\n'+END+'\n\n')


def render(package, state, imports):
    entries = {n['id']:n for n in state['graph']['nodes']}
    order = state['graph'].get('document_order') or [*state['accepted_order'],
        *(k for k in state['graph']['execution_order'] if k not in state['accepted_order'])]
    return header(package['theory'],imports)+''.join(block(entries[k],state['proofs'].get(k)) for k in order)+'end\n'


def parse(source, package, imports, *, locations=None):
    from regen.execution.proof_batches import _safe_text
    if not isinstance(source,str) or not source.startswith(header(package['theory'],imports)) or not source.endswith('end\n'):
        raise ValueError('preserve the theory header, planned imports, and final end')
    cursor = len(header(package['theory'],imports))
    body = source[cursor:-len('end\n')]
    fixed = {c['contract_id']:c for c in package['contracts']}
    contexts = {tuple(c.get('contract_owned_context',[])) for c in [*package['contracts'],*package.get('support_contracts',[])]}|{()}
    entries, proofs, seen = [], {}, set()
    while body.strip():
        cursor += len(body) - len(body.lstrip('\n'))
        body = body.lstrip('\n')
        entry_start = cursor
        first, sep, rest = body.partition('\n')
        if not sep or not first.startswith(START) or not first.endswith(' *)'):
            raise ValueError('each declaration must have a REGEN-BEGIN identity marker')
        meta = json.loads(first[len(START):-3])
        if not isinstance(meta,dict) or set(meta)!={'id','role','context'}:
            raise ValueError('entry metadata is exactly id, role, context')
        key, role, context = meta['id'], meta['role'], meta['context']
        if not isinstance(key,str) or not key or key in seen or role not in ('contract','helper','theorem'):
            raise ValueError('entries need unique nonempty IDs and contract/helper/theorem roles')
        if not isinstance(context,list) or any(not isinstance(x,str) for x in context) or tuple(context) not in contexts:
            raise ValueError('entry context must be an available fixed/support context')
        seen.add(key)
        rest_start = cursor + len(first) + 1
        chunk, sep, body = rest.partition('\n'+END+'\n')
        if not sep:
            raise ValueError('entry lacks REGEN-END')
        cursor = rest_start + len(chunk) + len('\n'+END+'\n')
        declaration, sep, proof = chunk.partition('\n'+PROOF+'\n')
        prefix, suffix = ''.join(x+'\n' for x in context), '\nend'*len(context)
        if not sep or not declaration.startswith(prefix) or (suffix and not proof.endswith(suffix)):
            raise ValueError('preserve proof marker and entry context boundaries')
        statement = declaration[len(prefix):]
        if suffix: proof = proof[:-len(suffix)]
        proof_start = rest_start + len(declaration) + len('\n'+PROOF+'\n')
        match = DECLARATION.match(statement)
        if not match: raise ValueError('entry must contain one named lemma/theorem declaration')
        if role=='contract':
            c = fixed.get(key)
            if c is None or statement!=c['exact_statement'] or context!=c.get('contract_owned_context',[]):
                raise ValueError('fixed contract statement/context cannot change')
        elif key in fixed:
            raise ValueError('fixed contract cannot become an auxiliary')
        _safe_text(statement,statement=True)
        entry = dict(meta,name=match[1],statement=statement)
        entries.append(entry)
        if proof.strip()!='oops':
            if not proof.strip(): raise ValueError('use oops for an open proof slot')
            _safe_text(proof)
            proofs[key]=proof
        if locations is not None:
            locations[key] = {'entry_start':entry_start, 'entry_end':cursor,
                              'proof_start':proof_start, 'proof_end':proof_start+len(proof)}
    if {n['id'] for n in entries if n['role']=='contract'} != set(fixed):
        raise ValueError('document must contain every fixed contract exactly once')
    if len({n['name'] for n in entries}) != len(entries):
        raise ValueError('duplicate declaration name in document')
    return entries,proofs


def candidate(package, state, source, imports, *, legacy=False):
    entries,proofs = parse(source,package,imports)
    index = build_index(package,entries,
        run_id=state['graph']['run_id'],revision=state['graph']['revision']+1)
    if legacy:
        # Replay only: preserve pre-index journal bindings byte-for-byte.
        from regen.planning.proof_graph import build_graph
        index = build_graph(package, {'generated_nodes':[n for n in entries if n['role']!='contract'],
            'contract_dependencies':{}, 'document_order':[n['id'] for n in entries]},
            run_id=state['graph']['run_id'], revision=state['graph']['revision']+1)
    order = [n['id'] for n in entries if n['id'] in proofs]
    index.update(context_policy='committed-prefix-v1',accepted_order=order,
        initial_graph_owner='File Planner',runtime_graph_owner='File Planner',execution_mode='file-planner-batch-v1')
    index['graph_payload_sha256']=index_payload_sha256(index)
    result=deepcopy(state)
    result.update(graph=index,proofs=proofs,accepted_order=order,
                  document_source_sha256=source_hash(source),document_imports=list(imports))
    return result


def same_document_context(old, new):
    return (all(old.get(key) == new.get(key) for key in ('context_revision', 'context_imports'))
            and ('document_imports' not in old or old['document_imports'] == new.get('document_imports')))


def baseline(old, new):
    """Reuse the longest identical proof prefix; recheck the affected suffix."""
    if not same_document_context(old, new):
        fresh = deepcopy(old)
        fresh['proofs'] = {}
        fresh['accepted_order'] = []
        fresh['graph']['accepted_order'] = []
        fresh['graph']['graph_payload_sha256'] = index_payload_sha256(fresh['graph'])
        return fresh, 'full'
    before = {n['id']:n for n in old['graph']['nodes']}
    after = {n['id']:n for n in new['graph']['nodes']}
    try:
        if 'declaration_index_version' not in new['graph']:
            from regen.planning.proof_graph import assert_green_nodes_unchanged
            assert_green_nodes_unchanged(old['graph'],new['graph'],set(old['proofs']))
        if any(k not in after or any(before[k].get(f) != after[k].get(f)
                for f in ('id','name','role','statement','context')) for k in old['proofs']):
            raise ValueError('changed accepted declaration')
        if new['accepted_order'][:len(old['accepted_order'])]!=old['accepted_order'] or any(new['proofs'].get(k)!=v for k,v in old['proofs'].items()):
            raise ValueError('changed accepted source')
        return old,'append'
    except ValueError:
        prefix = []
        for left, right in zip(old['accepted_order'], new['accepted_order']):
            if (left != right or left not in after
                    or any(before[left].get(f) != after[left].get(f)
                           for f in ('id', 'name', 'role', 'statement', 'context'))
                    or old['proofs'][left] != new['proofs'][left]):
                break
            prefix.append(left)
        fresh=deepcopy(old)
        fresh['proofs']={key:old['proofs'][key] for key in prefix}
        fresh['accepted_order']=prefix
        fresh['graph']['accepted_order']=prefix
        fresh['graph']['graph_payload_sha256']=index_payload_sha256(fresh['graph'])
        return fresh,'suffix' if prefix else 'full'


def selected_source(package, state, source, imports, entry_ids=None):
    """Project selected drafts plus every accepted proof, preserving source order."""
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
    existing={n['id']:n for n in state['graph']['nodes']}
    projected=[]
    for node in entries:
        key=node['id']
        if node['role']!='contract' and key not in keep:
            if key not in existing:
                continue  # An unrelated new declaration is still draft-only.
            node=existing[key]  # Defer edits to an unselected open declaration.
        projected.append(block(node, proofs.get(key) if key in keep else None))
    return header(package['theory'], imports) + ''.join(
        projected) + 'end\n'


def check_document(checker, old, new, source):
    from regen.execution.proof_batches import check_batch, _binding
    if 'document_imports' in new and new['document_imports'] != checker.imports():
        raise ValueError('document imports differ from the active checker context')
    base,mode=baseline(old,new)
    evidence=check_batch(checker,base,new)
    evidence.update(document_source=source,document_source_sha256=source_hash(source),
                    document_old_binding=_binding(old),document_check_mode=mode,
                    document_incremental_policy='longest-prefix-v1')
    return evidence


def execution_scope(old, new, evidence):
    """Observed execution scope, not a claim of acceptance or extra checking.

    Legacy rechecked_ids describes a candidate order, not native invocations.
    Unknown localization stays unknown; cached RED is never charged as execution.
    """
    mode = evidence.get('document_check_mode', 'append')
    prefix = list(baseline(old, new)[0]['accepted_order'])
    planned = [key for key in new['accepted_order'] if key not in prefix]
    check = evidence.get('check', {})
    cached = bool(evidence.get('cached_failure'))
    rows = {row['node_id']: row.get('status') for row in evidence.get('node_results', [])}
    known_executed = {'audited_green', 'completed_uncommitted', 'failed'}
    checked = [] if cached else [key for key in planned if rows.get(key) in known_executed]
    reused = (prefix if not cached and check.get('incremental')
              and check.get('check_scope') == 'committed-prefix-and-incremental-batch'
              and not check.get('failure_scope') else [])
    return {'planned_delta_ids': planned, 'checked_delta_ids': checked,
            'reused_prefix_ids': reused, 'cached_failure': cached,
            'execution_scope_complete': cached or all(rows.get(key) not in (None, 'unknown') for key in planned),
            'execution_scope_notice': 'Checked IDs identify observed executed candidates, not accepted proofs. '
                'Unreached/unknown entries are excluded; reused prefix IDs are not new checks.'}


def validate_document_commit(package, old, new, evidence):
    from regen.execution.proof_batches import validate_batch_commit, _binding
    source=evidence.get('document_source')
    if old is None or not isinstance(source,str) or evidence.get('document_old_binding')!=_binding(old):
        raise ValueError('document evidence has no matching accepted base')
    if evidence.get('document_publication_policy') == 'preserve-accepted-ids-v1':
        if set(old['proofs']) - set(new['proofs']):
            raise ValueError('diagnostic draft cannot remove accepted proofs')
    expected=candidate(package,old,source,evidence['imports'],
                       legacy='declaration_index_version' not in new['graph'])
    if ('document_imports' in new and new['document_imports'] != evidence['imports']
            or any(new.get(key) != old.get(key) for key in ('context_revision', 'context_imports'))):
        raise ValueError('document commit cannot change its bound imports context')
    if (_binding(expected)!=_binding(new) or new.get('document_source_sha256')!=source_hash(source)
            or evidence.get('document_source_sha256')!=source_hash(source)):
        raise ValueError('document evidence differs from exact source')
    base,mode=baseline(old,new)
    if evidence.get('document_incremental_policy') is None and mode == 'suffix':
        # Exact historical full-recheck evidence remains replayable.
        base=deepcopy(old)
        base['proofs']={};base['accepted_order']=[]
        base['graph']['accepted_order']=[]
        base['graph']['graph_payload_sha256']=index_payload_sha256(base['graph'])
        mode='full'
    if evidence.get('document_check_mode')!=mode: raise ValueError('document recheck scope mismatch')
    validate_batch_commit(base,new,evidence)


class DocumentStore:
    def __init__(self, directory, package, state, imports, *, generation_strategy=None,
                 allow_import_edits=False, **legacy_options):
        # Runtime callers supply one frozen strategy. Named bits remain only for
        # old adapters/tests, and cannot override a selected version.
        flags = dict.fromkeys(('require_sketch', 'require_use_sites', 'require_review',
            'require_assessment', 'require_phases', 'require_semantic_review', 'allow_formal_leaf',
            'allow_ordinary_helpers'), False)
        if set(legacy_options) - flags.keys():
            raise TypeError('unknown document workflow options: '+', '.join(sorted(set(legacy_options)-flags.keys())))
        if generation_strategy is not None:
            if legacy_options:
                raise ValueError('select one generation strategy; independent workflow overrides are unsupported')
            from regen.planning.generation_policy import policy_for
            flags.update(policy_for(generation_strategy).store_options())
        else:
            flags.update(legacy_options)
        from regen.planning.async_document import document_root
        self.root=document_root(directory);self.package=package;self.checked_imports=list(imports)
        self.allow_import_edits=allow_import_edits
        self.state=state
        for name, enabled in flags.items():
            setattr(self, name, enabled)
        self.root.mkdir(parents=True,exist_ok=True)
        self.path=self.root/'draft.thy'
        if not self.path.exists():
            self._write(render(package,state,imports),{'origin':'accepted-state'})

    @property
    def imports(self):
        if self.allow_import_edits and self.path.exists():
            return source_imports(self.path.read_text(), self.package['theory'])
        return list(self.checked_imports)

    def _source_imports(self, source):
        return (source_imports(source, self.package['theory'])
                if self.allow_import_edits else list(self.checked_imports))

    def read(self):
        source=self.path.read_text()
        imports=self._source_imports(source)
        entries,proofs=parse(source,self.package,imports)
        from regen.planning.helper_purposes import view
        from regen.planning.sketch_check import group_view
        from regen.planning.sketch_workflow import workflow_view
        return {'source':source,'source_sha256':source_hash(source),
                'draft_imports':imports,'checked_imports':list(self.checked_imports),
                'imports_pending':imports != self.checked_imports,
                'imports_editable':self.allow_import_edits,
                'sketch_required':self.require_sketch,
                'helper_use_sites_required':self.require_use_sites,
                'decomposition_review_required':self.require_review,
                'structural_assessment_required':self.require_assessment,
                'workflow':workflow_view(self) if self.require_review else {},
                'sketch_groups':group_view(self, entries, proofs),
                'helper_purposes':view(self._purposes(source_hash(source)),entries,proofs,self.state),
                'open_ids':[n['id'] for n in entries if n['id'] not in proofs],
                'notice':'Draft source, separate from accepted_source_sha256. Only check feedback status=accepted publishes this version; draft_checked is diagnostic only. oops slots are not premises.'}

    def _entry(self, source, entry_id):
        locations = {}
        entries, proofs = parse(source, self.package, self._source_imports(source), locations=locations)
        if not isinstance(entry_id, str) or entry_id not in locations:
            raise DocumentEditError('unknown document entry; read_theory for current entry IDs',
                code='unknown_entry', current_sha256=source_hash(source), entry_id=entry_id,
                available_entry_ids=[entry['id'] for entry in entries], draft_unchanged=True)
        entry = next(entry for entry in entries if entry['id'] == entry_id)
        return entry, locations[entry_id], proofs

    @staticmethod
    def _position(source, start, end):
        return {'start_offset':start, 'end_offset':end,
                'offset_unit':'unicode_codepoints',
                'start_line':source.count('\n', 0, start)+1,
                'end_line':source.count('\n', 0, max(start, end-1))+1}

    def read_entry(self, entry_id):
        """Read one exact editable proof, without exposing the other draft bodies."""
        source = self.path.read_text()
        entry, location, proofs = self._entry(source, entry_id)
        proof = source[location['proof_start']:location['proof_end']]
        sha = source_hash(source)
        return {'entry_id':entry_id, 'name':entry['name'], 'role':entry['role'],
                'statement':entry['statement'], 'context':entry['context'],
                'proof_body':proof, 'proof_sha256':source_hash(proof),
                'source_sha256':sha, 'expected_hash':sha, 'hash_scope':'document_source',
                'open_proof_slot':entry_id not in proofs,
                'accepted_proof_matches_draft':(self._source_imports(source) == self.checked_imports
                    and self.state['proofs'].get(entry_id) == proof),
                'entry_location':self._position(source, location['entry_start'], location['entry_end']),
                'proof_location':self._position(source, location['proof_start'], location['proof_end']),
                'notice':'Only proof_body is editable with edit_proof. expected_hash binds the entire current document, not proof_sha256. Saving a draft never accepts a proof.'}

    def _purposes(self, sha):
        pointer=self.root/'last-edit.json'
        if not pointer.exists(): return {}
        data=json.loads(pointer.read_text())
        if data.get('source_sha256') != sha or not data.get('helper_purpose_snapshot'): return {}
        key=data['helper_purpose_snapshot']
        if not isinstance(key,str) or len(key)!=64 or any(c not in '0123456789abcdef' for c in key):
            raise ValueError('invalid helper purpose snapshot')
        snapshot=json.loads((self.root/'helper-purposes'/f'{key}.json').read_text())
        if digest(snapshot)!=key or snapshot['source_sha256']!=sha:
            raise ValueError('helper purpose snapshot binding differs')
        return snapshot['records']

    def _write(self, source, origin, purposes=None, sketches=None, withdrawals=None):
        sha=source_hash(source)
        durable(self.root/'versions'/sha/'source.json',{'source':source},immutable=True)
        snapshot={'source_sha256':sha,'records':purposes or {}}
        key=digest(snapshot)
        durable(self.root/'helper-purposes'/f'{key}.json',snapshot,immutable=True)
        sketch_snapshot={'source_sha256':sha,'groups':sketches or []}
        sketch_key=digest(sketch_snapshot)
        durable(self.root/'sketch-plans'/f'{sketch_key}.json',sketch_snapshot,immutable=True)
        from regen.planning.sketch_workflow import withdrawal_snapshot
        withdrawn = withdrawal_snapshot(self, sha, sketch_key, withdrawals or {})
        # One owner serializes writes. Content-addressed versions preserve failed drafts.
        durable(self.root/'last-edit.json',{'source_sha256':sha,**origin,
            'helper_purpose_snapshot':key,'sketch_plan_snapshot':sketch_key,
            **({'sketch_withdrawal_snapshot':withdrawn} if withdrawn else {})})
        temp=self.path.with_suffix('.tmp');temp.write_text(source);temp.replace(self.path)

    def edit(self, proposal, origin):
        if set(proposal)-{'action','base_sha256','source','edits','imports','notes','helper_purposes','sketches'}:
            raise ValueError('edit_theory accepts base_sha256 and one of source, exact-text edits or imports')
        current=self.read()
        if proposal.get('base_sha256')!=current['source_sha256']:
            raise DocumentEditError('stale document; read_theory and apply edits to the current source hash',
                code='stale_document', current_sha256=current['source_sha256'],
                expected_hash=proposal.get('base_sha256'), hash_scope='document_source', draft_unchanged=True)
        if sum(key in proposal for key in ('source','edits','imports')) != 1:
            raise ValueError('provide exactly one of source, edits or imports')
        source=proposal.get('source',current['source'])
        if 'imports' in proposal:
            if not self.allow_import_edits:
                raise ValueError('imports edits are not enabled for this document')
            names = _import_names(proposal['imports'])
            prefix = header(self.package['theory'], current['draft_imports'])
            source = header(self.package['theory'], names) + current['source'][len(prefix):]
        if 'edits' in proposal:
            if not isinstance(proposal['edits'],list) or not proposal['edits']: raise ValueError('edits must be a nonempty list')
            for edit_index, edit in enumerate(proposal['edits']):
                valid_shape = (isinstance(edit,dict) and set(edit)=={'old','new'}
                               and all(isinstance(x,str) for x in edit.values()))
                match_count = source.count(edit['old']) if valid_shape and edit['old'] else None
                if not valid_shape or not edit['old'] or match_count != 1:
                    reason = ('invalid_edit_shape' if not valid_shape else 'empty_old' if not edit['old']
                              else 'old_not_found' if match_count == 0 else 'old_not_unique')
                    locations = {}
                    try:
                        parse(source, self.package, self._source_imports(source), locations=locations)
                    except ValueError:
                        locations = {}  # Earlier sequential edits may temporarily break framing.
                    matches, start = [], 0
                    while match_count and len(matches) < min(match_count, 10):
                        start = source.find(edit['old'], start)
                        end = start + len(edit['old'])
                        entry_ids = [key for key, loc in locations.items()
                                     if start < loc['entry_end'] and end > loc['entry_start']]
                        matches.append({**self._position(source,start,end), 'entry_ids':entry_ids})
                        start = end
                    raise DocumentEditError('each edit needs a unique nonempty exact old string and replacement',
                        code='exact_edit_rejected', current_sha256=current['source_sha256'],
                        edit_index=edit_index, edit_index_base=0, match_count=match_count,
                        reason=reason, matches=matches, matches_truncated=bool(match_count and match_count>10),
                        working_source_sha256=source_hash(source),
                        positions_basis='candidate after earlier edits in this request; none were saved',
                        draft_unchanged=True)
                source=source.replace(edit['old'],edit['new'],1)
        return self._save_edit(source, current, proposal, origin)

    def edit_proofs(self, proposal, origin):
        """Validate every proof span against one source, then save exactly once."""
        if (set(proposal) != {'action', 'expected_hash', 'proofs'}
                or proposal.get('action') != 'edit_proofs'
                or not isinstance(proposal.get('proofs'), list) or not proposal['proofs']):
            raise DocumentEditError('edit_proofs requires expected_hash and a nonempty proofs list',
                                    code='invalid_proof_edit', draft_unchanged=True)
        current = self.read()
        if proposal['expected_hash'] != current['source_sha256']:
            raise DocumentEditError('stale document; obtain the current source hash',
                code='stale_document', current_sha256=current['source_sha256'], draft_unchanged=True)
        edits, seen = [], set()
        for index, item in enumerate(proposal['proofs']):
            if (not isinstance(item, dict) or set(item) != {'entry_id', 'proof_body'}
                    or not isinstance(item['entry_id'], str) or item['entry_id'] in seen
                    or not isinstance(item['proof_body'], str)
                    or any(marker in item['proof_body'] for marker in (START, PROOF, END))):
                raise DocumentEditError('invalid or duplicate batch proof edit', code='invalid_proof_edit',
                                        edit_index=index, draft_unchanged=True)
            seen.add(item['entry_id'])
            try:
                _, location, _ = self._entry(current['source'], item['entry_id'])
            except ValueError as error:
                raise DocumentEditError(str(error), code='invalid_proof_edit',
                                        edit_index=index, draft_unchanged=True) from error
            edits.append((location['proof_start'], location['proof_end'], item['proof_body']))
        source = current['source']
        for start, end, proof in sorted(edits, reverse=True):
            source = source[:start]+proof+source[end:]
        saved = self._save_edit(source, current, proposal, origin)
        return {**saved, 'entry_ids': [item['entry_id'] for item in proposal['proofs']],
                'expected_hash': saved['source_sha256'], 'hash_scope': 'document_source',
                'atomic': True, 'acceptance': 'draft_only'}

    def edit_proof(self, proposal, origin):
        """Replace only one proof span; framework-owned declaration bytes stay fixed."""
        required = {'action','entry_id','proof_body','expected_hash'}
        if (not required <= set(proposal) or proposal.get('action') != 'edit_proof'
                or set(proposal)-required-{'notes','helper_purposes','sketches'}):
            raise DocumentEditError('edit_proof requires entry_id, proof_body and expected_hash',
                                    code='invalid_proof_edit', draft_unchanged=True)
        current = self.read()
        sha = current['source_sha256']
        if proposal['expected_hash'] != sha:
            raise DocumentEditError('stale document; read_entry again before editing its proof',
                code='stale_document', current_sha256=sha, expected_hash=proposal['expected_hash'],
                hash_scope='document_source', entry_id=proposal['entry_id'], draft_unchanged=True)
        proof = proposal['proof_body']
        if not isinstance(proof, str):
            raise DocumentEditError('proof_body must be a string', code='invalid_proof_body',
                current_sha256=sha, entry_id=proposal['entry_id'], draft_unchanged=True)
        if any(marker in proof for marker in (START, PROOF, END)):
            raise DocumentEditError('proof_body cannot contain document identity or proof markers',
                code='reserved_document_marker', current_sha256=sha,
                entry_id=proposal['entry_id'], draft_unchanged=True)
        _, location, _ = self._entry(current['source'], proposal['entry_id'])
        source = (current['source'][:location['proof_start']] + proof
                  + current['source'][location['proof_end']:])
        saved = self._save_edit(source, current, proposal, origin)
        return {**saved, 'entry_id':proposal['entry_id'], 'proof_sha256':source_hash(proof),
                'expected_hash':saved['source_sha256'], 'hash_scope':'document_source'}

    def _save_edit(self, source, current, proposal, origin):
        # Both editing interfaces use exactly the same validation/workflow gates.
        try:
            return self._validate_and_save(source, current, proposal, origin)
        except DocumentEditError:
            raise
        except ValueError as error:
            raise DocumentEditError(str(error), code='document_validation_failed',
                current_sha256=current['source_sha256'], entry_id=proposal.get('entry_id'),
                draft_unchanged=True) from error

    def _validate_and_save(self, source, current, proposal, origin):
        imports=self._source_imports(source)
        entries,proofs=parse(source,self.package,imports)
        if self.require_sketch:
            accepted = {n['id']:n for n in self.state['graph']['nodes'] if n['id'] in self.state['proofs']}
            if set(accepted)-{node['id'] for node in entries}:
                raise ValueError('sketch mode cannot remove accepted declarations')
            for node in entries:
                if node['id'] in accepted and any(node[k] != accepted[node['id']][k]
                        for k in ('name','role','statement','context')):
                    raise ValueError('sketch mode preserves accepted declarations; add a new grouped helper instead')
        from regen.planning.sketch_check import merge_groups
        sketches=merge_groups(self, entries, proofs, proposal.get('sketches', []))
        withdrawals = {}
        if self.require_review:
            from regen.planning.sketch_workflow import guard_revision
            withdrawals = guard_revision(self, entries, proofs, sketches)
        from regen.planning.helper_purposes import merge, view
        purposes=merge(self._purposes(current['source_sha256']),proposal.get('helper_purposes',{}),
                       entries,proofs,source_hash(source))
        self._write(source,origin,purposes,sketches,withdrawals)
        return {'status':'draft_saved','source_sha256':source_hash(source),'checked':False,
                'draft_imports':imports,'checked_imports':list(self.checked_imports),
                'imports_pending':imports != self.checked_imports,
                'helper_purposes':view(purposes,entries,proofs,self.state)}

    def checked_source(self, sha):
        source=self.path.read_text()
        if sha!=source_hash(source): raise ValueError('check requires the current source_sha256')
        return source
