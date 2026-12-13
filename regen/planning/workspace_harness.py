"""Trusted Initial Planning authority; never mounted into the model worker."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import threading

from regen.planning.catalog import CompactCatalog
from regen.planning.definition_queries import definition_ids, mentioned_identifiers
from regen.planning.owner_blind import short_view
from regen.planning.schema import (
    PREFLIGHT_THEORY,
    build_bundle,
    collect_upstream_theory_names,
    validate_draft,
)
from regen.preparation.planning_input import PlanningInputQueries
from regen.preparation.refine_campaign import write_immutable_json


def save(path, value):
    from regen.infrastructure.incremental_log import find_root, selected, write_artifact
    if selected(path) and find_root(path) is not None:
        return write_artifact(path, value, immutable=True)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


class WorkspaceHarness:
    def __init__(self, planning_input, output, native_check, *, visibility='owner-blind-v1',
                 base_import=None):
        self.path = Path(planning_input).resolve()
        self.input_sha256 = hashlib.sha256(self.path.read_bytes()).hexdigest()
        raw_source = json.loads(self.path.read_text(encoding='utf-8'))
        self.view = short_view(raw_source, visibility=visibility)
        self.queries = PlanningInputQueries(self.path)
        if self.queries.database_version != 2:
            raise ValueError('Workspace planning requires the verified v2 premise database.')
        self.output = Path(output)
        self.native_check = native_check
        self.lock = threading.RLock()

        identity = getattr(native_check, 'identity', None)
        checker_ctx = identity.get('context_assets') if isinstance(identity, dict) else None
        self.base_import = (
            base_import
            or (identity.get('base_import') if isinstance(identity, dict) else None)
            or 'Semantic_Base.Semantic_Root'
        )
        self.upstream_theories = collect_upstream_theory_names(
            self.view.payload,
            premise_database=self.queries.database,
            base_import=self.base_import,
            checker_context=checker_ctx,
        )
        self.catalog = CompactCatalog(
            self.view.payload,
            premise_database=self.queries.database,
        )

        public_identity = (
            {k: v for k, v in identity.items() if k != 'context_assets'}
            if isinstance(identity, dict) else None
        )
        write_immutable_json(self.output / 'control/input-binding.json', {
            'input_sha256': self.input_sha256,
            **({'contract_visibility': visibility} if visibility != 'owner-blind-v1' else {}),
            'premise_database_sha256': self.queries.input['parent_premises']['database_sha256'],
            'base_import': self.base_import,
            'checker': public_identity,
        })
        self.active_call = None
        self.state_path = self.output / 'control/state.json'
        self.state = (
            json.loads(self.state_path.read_text(encoding='utf-8'))
            if self.state_path.exists()
            else {'inspected_contracts': {}, 'inspected_premises': {}, 'sequence': 0}
        )
        self.checkpoint_path = self.output / 'control/draft-checkpoint.json'
        submitted = self.output / 'control/submitted.json'
        self.submitted = json.loads(submitted.read_text(encoding='utf-8')) if submitted.exists() else None

        save(self.output / 'agent-input.json', self.view.payload)
        save(self.output / 'private-contract-map.json', self.view.to_original)
        save(self.output / 'planner-validation-input.json', self.view.canonical_payload)

    def _save_draft_checkpoint(self, proposal, notes_text=None):
        """Persist the latest partially-validated draft + notes bound to input_sha256."""
        record = {
            'input_sha256': self.input_sha256,
            'sequence': self.state['sequence'],
            'call_number': self.active_call,
            'proposal': deepcopy(proposal),
            'notes_text': notes_text if isinstance(notes_text, str) else None,
        }
        save(self.checkpoint_path, record)

    def latest_checkpoint(self):
        """Return the latest validated checkpoint bound to this exact input, or None."""
        if not self.checkpoint_path.is_file():
            return None
        try:
            record = json.loads(self.checkpoint_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict) or record.get('input_sha256') != self.input_sha256:
            return None
        check = validate_draft(
            self.view.payload,
            record.get('proposal'),
            upstream_theories=self.upstream_theories,
            require_complete=False,
        )
        if not check['draft_valid']:
            return None
        return record

    def public_records(self, records):
        visible = []
        for record in records:
            try:
                self.view.assert_no_owner_disclosure(json.dumps(record, ensure_ascii=False))
            except ValueError:
                continue
            visible.append(record)
        return visible

    def inspect(self, ids):
        records = self.public_records(self.queries.inspect_parent_premises(ids))
        self.state['inspected_premises'].update({r['record_id']: r for r in records})
        return records

    def dispatch(self, request):
        with self.lock:
            self.state['sequence'] += 1
            number = self.state['sequence']
            try:
                result = self._dispatch(request)
                self.view.assert_no_owner_disclosure(json.dumps(result, ensure_ascii=False))
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                message = str(error)
                try:
                    self.view.assert_no_owner_disclosure(message)
                except ValueError:
                    message = 'Private source-context diagnostic withheld; inspect public contracts and contexts.'
                result = {'valid': False, 'error': message}
            save(self.output / f'queries/{number:06d}.json', {
                'sequence': number,
                'request': request,
                'response': result,
                'call_number': self.active_call,
            })
            save(self.state_path, self.state)
            return result

    def _dispatch(self, request):
        if not isinstance(request, dict):
            raise ValueError('Expected a request object.')
        action = request.get('action')
        values = request.get('values', [])
        limit = request.get('limit', 24)
        offset = request.get('offset', 0)
        if not isinstance(values, list) or not all(isinstance(x, str) for x in values):
            raise ValueError('values must be strings')
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise ValueError('limit must be 1 to 50')
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 2**63 - 1:
            raise ValueError('offset must be a nonnegative integer')

        if action == 'catalog':
            unassigned = bool(request.get('unassigned', False))
            assigned_ids = None
            if 'proposal' in request or unassigned:
                if 'proposal' not in request:
                    raise ValueError('unassigned catalog filter requires live plan.json')
                partial = validate_draft(
                    self.view.payload,
                    request['proposal'],
                    upstream_theories=self.upstream_theories,
                    require_complete=False,
                )
                if not partial['draft_valid']:
                    return partial
                assigned_ids = {
                    cid
                    for t in request['proposal'].get('theories', [])
                    for cid in t.get('contract_ids', [])
                }
            page = self.catalog.query(
                offset=offset,
                limit=limit,
                context_id=request.get('context_id'),
                identifier=request.get('identifier'),
                assigned_ids=assigned_ids,
                unassigned_only=unassigned,
            )
            if offset == 0 and not request.get('context_id') and not request.get('identifier') and not unassigned:
                page['summary'] = self.catalog.summary_metadata()
            return page

        if action == 'context':
            return {'contexts': self.catalog.expand_contexts(values or None)}

        if action == 'contracts':
            if not values or len(values) > 50 or len(set(values)) != len(values):
                raise ValueError('Provide 1 to 50 unique public Spec IDs; use `catalog` for paged browsing.')
            if not set(values) <= self.view.public_contracts.keys():
                unknown = sorted(set(values) - self.view.public_contracts.keys())
                raise ValueError('Unknown public Spec ID: ' + ', '.join(unknown))
            records = [deepcopy(self.view.public_contracts[x]) for x in values]
            self.state['inspected_contracts'].update({x['contract_id']: x for x in records})
            return {'records': records}

        if action in {'search', 'definitions'}:
            query = ' '.join(values).strip()
            if not query:
                raise ValueError('Provide a fact name, definition name, or concept.')
            if action == 'search':
                profiles = [p['context_profile_id'] for p in self.view.payload['context_profiles']]
                hits = self.queries.search_parent_premises(query, context_profile_ids=profiles, limit=limit)
                visible = self.public_records(hits)
                return {
                    'records': visible,
                    'withheld_records': len(hits) - len(visible),
                    'notice': 'Inspect complete statements before reuse.',
                }
            ids, next_offset = definition_ids(self.queries.database, query.split(), limit, offset)
            records = self.inspect(ids) if ids else []
            return {
                'records': records,
                'next_offset': next_offset,
                'withheld_records': len(ids) - len(records),
                'mentioned_identifiers': {r['record_id']: mentioned_identifiers(r) for r in records},
                'notice': 'Lexical identifiers are navigation aids, not a certified call graph.',
            }

        if action == 'inspect':
            if not values or len(values) > 50:
                raise ValueError('Inspect 1 to 50 premise IDs.')
            records = self.inspect(values)
            return {
                'records': records,
                'withheld_records': len(values) - len(records),
            }

        if action in {'status', 'validate'}:
            proposal = request.get('proposal')
            result = validate_draft(
                self.view.payload,
                proposal,
                upstream_theories=self.upstream_theories,
                require_complete=False,
                unassigned_offset=offset,
                unassigned_limit=limit,
            )
            if result['draft_valid']:
                self._save_draft_checkpoint(proposal, request.get('notes_text'))
            return result

        if action in {'preflight', 'submit'}:
            proposal = request.get('proposal')
            result = validate_draft(
                self.view.payload,
                proposal,
                upstream_theories=self.upstream_theories,
                require_complete=True,
                unassigned_offset=offset,
                unassigned_limit=limit,
            )
            if not result['valid']:
                return result
            self._save_draft_checkpoint(proposal, request.get('notes_text'))
            identity = hashlib.sha256(json.dumps(proposal, sort_keys=True).encode()).hexdigest()
            cache = self.output / f'preflight/{identity}/result.json'
            native = json.loads(cache.read_text(encoding='utf-8')) if cache.exists() else None
            if not native or not native['valid']:
                attempt = cache.parent / f'attempt-{len(list(cache.parent.glob("attempt-*"))) + 1:04d}'
                native = self.native_check(self.view.payload, proposal, attempt)
                native = {**native, 'attempt': attempt.name}
                save(cache, native)
            if not native['valid']:
                return {'valid': False, 'stage': 'native-declaration-preflight', **native}
            if action == 'submit':
                if self.submitted is not None and self.submitted['proposal'] != proposal:
                    raise ValueError('A plan was already submitted; end this call.')
                self.submitted = {
                    'proposal': deepcopy(proposal),
                    'preflight_sha256': identity,
                    'preflight_result_sha256': hashlib.sha256(cache.read_bytes()).hexdigest(),
                    'call_number': self.active_call,
                }
                save(self.output / 'control/submitted.json', self.submitted)
            return {
                **result,
                'native_preflight': 'pass',
                'submitted': action == 'submit',
                'notice': 'Fixed declarations elaborate in their base context; no proof has been checked.',
            }

        raise ValueError('Unknown operation.')

    def artifacts(self):
        if self.submitted is None:
            raise ValueError('No explicit valid submission.')
        public = self.submitted['proposal']
        identity = hashlib.sha256(json.dumps(public, sort_keys=True).encode()).hexdigest()
        cache = self.output / f'preflight/{identity}/result.json'
        if (identity != self.submitted['preflight_sha256']
                or hashlib.sha256(cache.read_bytes()).hexdigest() != self.submitted['preflight_result_sha256']):
            raise ValueError('Submitted plan/preflight evidence integrity mismatch.')
        native = json.loads(cache.read_text(encoding='utf-8'))
        source = cache.parent / native['attempt'] / 'source'
        for name, digest_hex in native.get('source_sha256', {}).items():
            if Path(name).name != name or hashlib.sha256((source / name).read_bytes()).hexdigest() != digest_hex:
                raise ValueError('Preflight source integrity mismatch.')
        if native.get('log_sha256'):
            if hashlib.sha256((source / (PREFLIGHT_THEORY + '.log')).read_bytes()).hexdigest() != native['log_sha256']:
                raise ValueError('Preflight log integrity mismatch.')
        validation = validate_draft(
            self.view.payload,
            public,
            upstream_theories=self.upstream_theories,
            require_complete=True,
        )
        if not validation['valid']:
            raise ValueError('Submitted plan fails submission static validation.')
        canonical = self.view.decode(public)
        bundle = build_bundle(self.view.canonical_payload, canonical, base_import=self.base_import)
        save(self.output / 'agent-proposal.json', public)
        for rel, content in bundle.items():
            save(self.output / 'bundle' / rel, content)
        return canonical, bundle
