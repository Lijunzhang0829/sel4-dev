"""Initial Planning schema (v7), partial draft validation, and submission static checks."""
from collections import Counter
from copy import deepcopy
from pathlib import Path
import re
import sqlite3

from regen.preparation.refine_campaign import sha256_json

SCHEMA_VERSION = 7
PREFLIGHT_THEORY = 'Planner_Preflight_All'
NAME_RE = re.compile(r'[A-Za-z][A-Za-z0-9_]*\Z')


def collect_upstream_theory_names(payload, *, premise_database=None, base_import=None,
                                  checker_context=None):
    """Collect forbidden upstream theory names (qualified and base names).

    Covers base_import, loaded/available upstream .thy stems in semantic_workspace
    and l4v non-target directories, plus premises.owner_theory in parent-premises.sqlite
    so fact-less wrapper/syntax theories are not missed.
    """
    names = {'Main', 'Pure', 'HOL', PREFLIGHT_THEORY}

    def add_name(raw):
        if not isinstance(raw, str) or not raw.strip():
            return
        raw = raw.strip()
        names.add(raw)
        names.add(raw.rsplit('.', 1)[-1])

    add_name(base_import)
    for profile in payload.get('context_profiles', ()) or ():
        for imp in profile.get('imports', ()) or ():
            add_name(imp)
        add_name(profile.get('base_import'))

    if premise_database is not None and Path(premise_database).is_file():
        with sqlite3.connect(f'file:{Path(premise_database).resolve()}?mode=ro', uri=True) as db:
            for (owner,) in db.execute('SELECT DISTINCT owner_theory FROM premises'):
                add_name(owner)

    if isinstance(checker_context, dict):
        add_name(checker_context.get('base_import'))
        sem_ws = checker_context.get('semantic_workspace')
        if sem_ws and Path(sem_ws).is_dir():
            for thy in Path(sem_ws).rglob('*.thy'):
                add_name(thy.stem)
        l4v = checker_context.get('l4v')
        if l4v and Path(l4v).is_dir():
            for thy in Path(l4v).rglob('*.thy'):
                add_name(thy.stem)

    return frozenset(names)


def validate_draft(payload, proposal, *, upstream_theories=(), require_complete=False,
                   unassigned_offset=0, unassigned_limit=24):
    """Validate an Initial Planning draft.

    When ``require_complete=False`` (partial draft check), checks only local
    invariants (legal names, no unknown IDs, no duplicate assignments, no
    intra-theory short-name collisions, valid suggested_imports targets) and
    reports unassigned count + paged unassigned IDs without treating missing
    coverage as an error.

    When ``require_complete=True`` (preflight / submit), additionally enforces
    100% exact-once coverage, nonempty theories (no empty contract_ids), and
    nonempty rationale strings. Single-theory and multi-theory plans are equally valid.
    """
    errors = []

    def err(path, message, **details):
        errors.append({'path': path, 'message': message, **details})

    if not isinstance(proposal, dict):
        err('', 'Proposal must be a JSON object.')
        return {'valid': False, 'draft_valid': False, 'ready_for_submit': False, 'errors': errors}

    allowed_top = {'schema_version', 'theories', 'notes', 'knowledge_associations'}
    unknown_top = sorted(set(proposal) - allowed_top)
    if unknown_top:
        err('', 'Unknown top-level fields.', unknown=unknown_top)
    if proposal.get('schema_version') != SCHEMA_VERSION:
        err('/schema_version', f'Expected schema_version {SCHEMA_VERSION}.',
            actual=proposal.get('schema_version'))
    if 'notes' in proposal and not isinstance(proposal['notes'], str):
        err('/notes', 'notes must be a string.')

    theories = proposal.get('theories')
    if not isinstance(theories, list):
        err('/theories', 'Expected a list of theory groups.')
        return {'valid': False, 'draft_valid': False, 'ready_for_submit': False, 'errors': errors}

    contracts_by_id = {c['contract_id']: c for c in payload['contracts']}
    upstream_lower = {n.lower(): n for n in upstream_theories}
    upstream_lower[PREFLIGHT_THEORY.lower()] = PREFLIGHT_THEORY

    seen_names_lower = {}
    declared_names = set()
    for t in theories:
        if isinstance(t, dict) and isinstance(t.get('name'), str) and NAME_RE.fullmatch(t['name']):
            declared_names.add(t['name'])

    assigned_owner = {}
    groups_summary = []
    empty_theories = []

    for idx, theory in enumerate(theories):
        tpath = f'/theories/{idx}'
        if not isinstance(theory, dict):
            err(tpath, 'Each theory entry must be an object.')
            continue
        allowed_fields = {'name', 'rationale', 'contract_ids', 'suggested_imports'}
        missing_fields = sorted({'name', 'rationale', 'contract_ids'} - set(theory))
        extra_fields = sorted(set(theory) - allowed_fields)
        if missing_fields or extra_fields:
            err(tpath, 'Theory fields must be name, rationale, contract_ids, and optional suggested_imports.',
                missing=missing_fields, unknown=extra_fields)
            continue

        name = theory['name']
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            err(tpath + '/name', 'Theory name must match [A-Za-z][A-Za-z0-9_]* (no hyphens or spaces).',
                value=name)
        else:
            low = name.lower()
            if low == PREFLIGHT_THEORY.lower():
                err(tpath + '/name', f'{PREFLIGHT_THEORY} is reserved for native declaration preflight.',
                    value=name)
            elif low in upstream_lower:
                err(tpath + '/name', 'Theory name collides with reserved/upstream theory.',
                    value=name, upstream=upstream_lower[low])
            if low in seen_names_lower:
                err(tpath + '/name', 'Theory names must be case-insensitively unique.',
                    value=name, first_path=seen_names_lower[low])
            else:
                seen_names_lower[low] = tpath + '/name'

        rationale = theory['rationale']
        if not isinstance(rationale, str):
            err(tpath + '/rationale', 'rationale must be a string.')
        elif require_complete and not rationale.strip():
            err(tpath + '/rationale', 'rationale must be nonempty on submission.')

        cids = theory['contract_ids']
        if not isinstance(cids, list) or not all(isinstance(x, str) for x in cids):
            err(tpath + '/contract_ids', 'contract_ids must be a list of Spec ID strings.')
            cids = []
        else:
            dup_in_group = sorted(k for k, n in Counter(cids).items() if n > 1)
            if dup_in_group:
                err(tpath + '/contract_ids', 'Duplicate Spec IDs within theory.', values=dup_in_group)
            unknown_ids = sorted(set(cids) - set(contracts_by_id))
            if unknown_ids:
                err(tpath + '/contract_ids', 'Unknown Spec IDs.', values=unknown_ids)

            short_names = {}
            for cid in dict.fromkeys(cids):
                if cid not in contracts_by_id:
                    continue
                if cid in assigned_owner:
                    err(tpath + '/contract_ids', 'Spec ID already assigned to another theory.',
                        contract_id=cid, other_theory=assigned_owner[cid])
                else:
                    assigned_owner[cid] = name
                sname = contracts_by_id[cid]['name']
                if sname in short_names:
                    err(tpath + '/contract_ids',
                        'Duplicate Spec short declaration name within the same theory '
                        '(incompatible with exported-name audit resolution).',
                        short_name=sname, contract_ids=[short_names[sname], cid])
                else:
                    short_names[sname] = cid

            if not cids:
                empty_theories.append(name if isinstance(name, str) else tpath)

        suggested = theory.get('suggested_imports', [])
        if not isinstance(suggested, list) or not all(isinstance(x, str) for x in suggested):
            err(tpath + '/suggested_imports', 'suggested_imports must be a list of theory names.')
        else:
            seen_sug = set()
            for j, target in enumerate(suggested):
                spath = f'{tpath}/suggested_imports/{j}'
                if isinstance(name, str) and target.lower() == name.lower():
                    err(spath, 'Self suggested_import is not allowed.', value=target)
                elif target in seen_sug:
                    err(spath, 'Duplicate suggested_import entry.', value=target)
                elif target not in declared_names:
                    err(spath, 'suggested_import must point to an existing theory in this plan.',
                        value=target)
                seen_sug.add(target)

        groups_summary.append({
            'name': name,
            'count': len(cids),
            'rationale': rationale if isinstance(rationale, str) else '',
        })

    if 'knowledge_associations' in proposal:
        assocs = proposal['knowledge_associations']
        if not isinstance(assocs, list):
            err('/knowledge_associations', 'knowledge_associations must be a list.')
        else:
            for idx, assoc in enumerate(assocs):
                apath = f'/knowledge_associations/{idx}'
                if not isinstance(assoc, dict) or set(assoc) != {'theories', 'reason'}:
                    err(apath, 'Each knowledge_association requires theories and reason.')
                    continue
                tlist = assoc['theories']
                if (not isinstance(tlist, list) or len(tlist) < 2
                        or not all(isinstance(x, str) for x in tlist)
                        or len(set(tlist)) != len(tlist)
                        or not set(tlist) <= declared_names):
                    err(apath + '/theories',
                        'knowledge_association.theories must list >=2 distinct existing theories.')
                if not isinstance(assoc['reason'], str) or not assoc['reason'].strip():
                    err(apath + '/reason', 'knowledge_association.reason must be nonempty text.')

    unassigned_all = [
        c['contract_id'] for c in payload['contracts']
        if c['contract_id'] not in assigned_owner
    ]
    unassigned_count = len(unassigned_all)
    draft_valid = len(errors) == 0

    has_empty_rationale = any(
        not isinstance(t.get('rationale'), str) or not t['rationale'].strip()
        for t in theories if isinstance(t, dict)
    )
    ready_for_submit = (
        draft_valid
        and len(theories) >= 1
        and unassigned_count == 0
        and len(empty_theories) == 0
        and not has_empty_rationale
    )

    if require_complete:
        if not theories:
            err('/theories', 'At least one theory group is required for submission.')
        if empty_theories:
            err('/theories', 'Empty theories with no assigned Specs are not allowed on submission.',
                empty_theories=empty_theories)
        if unassigned_count > 0:
            err('/theories', 'Every fixed Spec must be assigned to exactly one theory.',
                unassigned_count=unassigned_count,
                sample_unassigned_ids=unassigned_all[:20])

    valid = len(errors) == 0
    page = unassigned_all[unassigned_offset:unassigned_offset + unassigned_limit]
    next_offset = (
        unassigned_offset + unassigned_limit
        if unassigned_offset + unassigned_limit < unassigned_count else None
    )

    return {
        'valid': valid,
        'draft_valid': draft_valid,
        'ready_for_submit': ready_for_submit,
        'assigned_count': len(assigned_owner),
        'total_contracts': len(contracts_by_id),
        'unassigned_count': unassigned_count,
        'unassigned_ids': page,
        'unassigned_offset': unassigned_offset,
        'next_unassigned_offset': next_offset,
        'empty_theories': empty_theories,
        'groups': groups_summary,
        'errors': errors,
    }


def build_bundle(payload, proposal, *, base_import):
    """Build canonical frozen initial organization artifacts from a validated proposal."""
    contracts_by_id = {c['contract_id']: deepcopy(c) for c in payload['contracts']}
    theories_out = []
    files_out = []
    artifacts = {}

    for idx, theory in enumerate(proposal['theories'], 1):
        slot = f'Generated_{idx:02d}.thy'
        owned = [contracts_by_id[cid] for cid in theory['contract_ids']]
        suggested = list(theory.get('suggested_imports', []))
        entry = {
            'theory': theory['name'],
            'file_slot': slot,
            'rationale': theory['rationale'],
            'contract_ids': list(theory['contract_ids']),
            'contracts': owned,
            'required_base_import': base_import,
            'suggested_imports': suggested,
        }
        theories_out.append(entry)
        projection_rel = f'projections/{Path(slot).stem}.json'
        projection = {
            'schema_version': SCHEMA_VERSION,
            'planning_input_id': payload.get('planning_input_id'),
            **entry,
        }
        artifacts[projection_rel] = projection
        files_out.append({
            'theory': theory['name'],
            'file_slot': slot,
            'order': idx,
            'contract_ids': list(theory['contract_ids']),
            'suggested_imports': suggested,
            'projection': projection_rel,
            'projection_sha256': sha256_json(projection),
        })

    plan_core = {
        'schema_version': SCHEMA_VERSION,
        'artifact_type': 'repository-initial-organization',
        'planning_input_id': payload.get('planning_input_id'),
        'required_base_import': base_import,
        'theories': theories_out,
        'knowledge_associations': deepcopy(proposal.get('knowledge_associations', [])),
        'semantics': {
            'suggested_imports_block_startup': False,
            'initial_required_generated_imports': False,
            'exact_once_contract_ownership': True,
        },
    }
    plan_id = 'initial-plan:' + sha256_json(plan_core)[:20]
    plan_doc = {'plan_id': plan_id, **plan_core}
    for rel, proj in list(artifacts.items()):
        proj['plan_id'] = plan_id
    for item in files_out:
        item['projection_sha256'] = sha256_json(artifacts[item['projection']])

    artifacts['repository-plan.json'] = plan_doc
    artifacts['file-generation-list.json'] = {
        'schema_version': SCHEMA_VERSION,
        'plan_id': plan_id,
        'files': files_out,
    }
    return artifacts
