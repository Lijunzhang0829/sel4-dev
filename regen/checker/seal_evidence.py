"""Fail-closed, self-contained seal certificates. No filesystem reads on replay."""
import hashlib
from pathlib import Path
import re
from regen import removesuffix
from regen.checker._runtime_io import digest
from regen.checker.isabelle_node_checker import IsabelleChecker
from regen.checker.checker_policy import resolve_complete_context_policy

AUDIT_POLICY = 'declaration-export-audit-v1'


def _checkpoint_theory_name(file_slot):
    try:
        from regen.execution.proof_session_runner import generated_checkpoint_theory
    except ImportError:
        stem = removesuffix(Path(file_slot).name, '.thy')
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', stem):
            raise ValueError('invalid checkpoint theory file_slot: ' + repr(file_slot))
        return stem
    return generated_checkpoint_theory(file_slot)


def _validate_partial_export_scope(state, export_scope, *, runtime, expected_imports, expected_package):
    try:
        from regen.execution.partial_theory_export import validate_export_scope
    except ImportError:
        if not isinstance(export_scope, dict):
            raise ValueError('partial export requires a valid export_scope mapping')
        projected = export_scope.get('graph')
        if not isinstance(projected, dict) or not isinstance(projected.get('nodes'), list):
            raise ValueError('standalone partial export scope requires a projected graph')
        node_ids = {n['id'] for n in projected['nodes']}
        if set(state['proofs']) != node_ids or set(projected.get('execution_order', [])) != node_ids:
            raise ValueError('partial export projected graph does not match proved nodes')
        return projected
    return validate_export_scope(
        state, export_scope, runtime=runtime,
        expected_imports=expected_imports, expected_package=expected_package,
    )


def _bytes(row, key):
    value = row.get(key + '_content')
    if not isinstance(value, str) or hashlib.sha256(value.encode()).hexdigest() != row.get(key + '_sha256'):
        raise ValueError('seal lacks bound ' + key + ' bytes')
    return value


def _native(row, source=True):
    if row.get('verdict') != 'green' or type(row.get('returncode')) is not int or row['returncode'] != 0:
        raise ValueError('seal native check did not succeed')
    _bytes(row, 'log')
    return _bytes(row, 'source') if source else None


def state_binding(state):
    return digest({k:state[k] for k in ('graph','proofs','accepted_order')})


def validate_seal(state, evidence, *, expected_imports=None, base_session=None, runtime=None,
                  expected_package=None):
    # v3 is a complete seal; v4 adds an explicitly scoped positive-only export.
    # Older weak seals still require explicit re-sealing. Historical v3 renderer
    # compatibility never skips the source, native receipt or build checks.
    version = evidence.get('seal_evidence_version')
    if version not in (3, 4):
        raise ValueError('seal needs bound v3/v4 native evidence; legacy runs require explicit re-seal')
    if state['seal_id'] != 'theory-seal:' + digest(evidence)[:20]:
        raise ValueError('seal ID differs from evidence')
    if evidence.get('state_binding') != state_binding(state):
        raise ValueError('seal state binding mismatch')
    imports = evidence.get('imports')
    if not isinstance(imports,list) or not imports or any(not isinstance(x,str) for x in imports):
        raise ValueError('seal imports missing')
    if expected_imports is not None and imports != expected_imports:
        raise ValueError('seal imports differ from frozen journal imports')
    if base_session is not None and evidence.get('base_session') != base_session:
        raise ValueError('seal base session differs from frozen run')
    renderer = object.__new__(IsabelleChecker); renderer.imports = lambda: imports
    renderer.base_session = evidence.get('base_session', 'Semantic_Base')
    policy = resolve_complete_context_policy(runtime or {})
    if evidence.get('complete_context_policy') != policy:
        raise ValueError('seal render policy differs from frozen run')
    renderer.complete_context_policy = policy
    graph, proofs = state['graph'], state['proofs']
    if version == 4:
        if state.get('status') != 'exported_partial':
            raise ValueError('partial export cannot claim the whole theory was proved')
        graph = _validate_partial_export_scope(
            state, evidence.get('export_scope'), runtime=runtime,
            expected_imports=imports, expected_package=expected_package,
        )
    elif state.get('status') == 'exported_partial' or 'export_scope' in evidence:
        raise ValueError('partial export requires a version 4 scope certificate')
    stem = removesuffix(graph['file_slot'],'.thy')
    source = evidence.get('source_text')
    if not isinstance(source,str) or digest(source) != evidence.get('source_hash'):
        raise ValueError('sealed source hash mismatch')
    match = re.match(r'theory ([A-Za-z0-9_]+)\n',source)
    if not match or source not in (
        renderer.complete_source(graph, proofs, theory_name=match[1]),
        renderer.complete_source(graph, proofs, theory_name=match[1], timing_markers=True),
    ):
        raise ValueError('seal source differs from accepted state')
    if match[1] != _checkpoint_theory_name(graph['file_slot']):
        raise ValueError('published theory name mismatch')
    complete = _native(evidence.get('complete',{}))
    if complete != renderer._complete_theory_source(graph,proofs,theory_name='Complete_'+stem,diagnostic_markers=True):
        raise ValueError('complete check differs from accepted source')
    dependencies = evidence.get('dependencies',{})
    native_source = _native(dependencies)
    audit = dependencies.get('complete_theory_audit',{})
    certificates = audit.get('proof_dependencies',{})
    if set(certificates) != set(proofs):
        raise ValueError('seal dependency certificate coverage mismatch')
    audit_policy = evidence.get('audit_policy')
    from regen.checker.deferred_audit import policy as resolve_audit_policy
    requested_audit_policy = resolve_audit_policy(runtime or {})
    if audit_policy in (AUDIT_POLICY, 'declaration-export-deferred-v2'):
        if audit_policy != requested_audit_policy:
            raise ValueError('seal audit policy differs from frozen run')
        renderer.audit_policy = audit_policy
        expected_audit = renderer.complete_audit_source(graph, proofs)
    elif version == 3 and 'audit_policy' not in evidence and requested_audit_policy == AUDIT_POLICY:
        # Existing v3 seals predate declaration-bound audits. Accept only the
        # exact historical renderer; this branch also supports immutable seal
        # reuse in a continuation without pretending it is new certification.
        from regen.checker.legacy_seal_audit import legacy_complete_audit_source
        expected_audit = legacy_complete_audit_source(renderer, graph, proofs)
    else:
        raise ValueError('unsupported seal audit policy')
    if native_source != expected_audit:
        raise ValueError('dependency audit source mismatch')
    raw = evidence.get('dependency_receipts',{})
    if set(raw) != set(proofs):
        raise ValueError('native dependency receipts missing')
    legacy_v3_audit = (version == 3 and 'audit_policy' not in evidence)
    for key, cert in certificates.items():
        text = _bytes(raw[key],'raw'); deps=[]; skip=[]; oracles=[]; exported=[]
        for line in text.splitlines():
            fields=line.split('\t'); tag=fields.pop(0)
            try: fields=[bytes.fromhex(x).decode() for x in fields]
            except (ValueError,UnicodeError) as exc: raise ValueError('bad dependency receipt') from exc
            if tag=='THM_DEP' and len(fields)==2: deps.append({'canonical_name':fields[0],'fact_index':int(fields[1])})
            elif tag=='EXPORTED_THM' and len(fields)==2: exported.append({'canonical_name':fields[0],'fact_index':int(fields[1])})
            elif tag=='HAS_SKIP_PROOF' and len(fields)==1: skip.append(fields[0])
            elif tag=='ORACLE_COUNT' and len(fields)==1: oracles.append(fields[0])
            else: raise ValueError('unknown dependency receipt field')
        if skip!=['false'] or cert.get('has_skip_proof') is not False or cert.get('dependencies')!=deps or cert.get('node_id')!=key:
            raise ValueError('native dependency receipt mismatch/admitted proof')
        if exported and cert.get('exported_facts') != exported:
            raise ValueError('native dependency receipt exported fact identity mismatch')
        if not legacy_v3_audit:
            if oracles != ['0'] or cert.get('oracle_count') != 0:
                raise ValueError('native dependency receipt lacks clean zero-oracle audit')
        elif oracles and (oracles != ['0'] or cert.get('oracle_count', 0) != 0):
            raise ValueError('native dependency receipt contains oracle dependency')
    build=evidence.get('build',{}); _native(build,source=False)
    sources=build.get('source_files',{}); names=build.get('theories',[])
    if not names or names[-1]!=match[1] or set(sources)!=set(names) or sources[match[1]]!=source:
        raise ValueError('session build source coverage mismatch')
    if build.get('session') != 'Sealed_Refine':
        raise ValueError('seal requires isolated child session build')
    providers = names[:-1]
    bindings = state.get('context_provider_bindings', [])
    if any('direct' in b for b in bindings):
        direct = ['Generated_Refine.' + b['checkpoint'] for b in bindings if b['direct']]
        if (not direct or imports != direct or providers != [b['checkpoint'] for b in bindings]
                or len(providers) != len(set(providers))
                or evidence.get('provider_closure') != bindings
                or any(digest(sources[b['checkpoint']]) != b['source_hash'] for b in bindings)):
            raise ValueError('sealed provider closure or direct imports mismatch')
    elif providers:
        all_provider_imports = ['Generated_Refine.' + name for name in providers]
        linear_provider_imports = ['Generated_Refine.' + providers[-1]]
        import_all = evidence.get('import_all_previous')
        if import_all is True:
            valid_imports = (imports == all_provider_imports)
        elif import_all is False:
            valid_imports = (imports == linear_provider_imports)
        else:
            valid_imports = imports in (all_provider_imports, linear_provider_imports)
        if not valid_imports:
            raise ValueError('build providers differ from checked imports')
    from regen.checker.native_runtime import STANDALONE_BASES
    definitions = ['session Generated_Refine = '+evidence['base_session']+' +',
        *([] if evidence['base_session'] in STANDALONE_BASES else
          ['  sessions','    Lib','    CorresK','    AInvs']), '  theories',
        *('    '+n for n in providers),''] if providers else []
    definitions += ['session Sealed_Refine in "sealed-session" = ' +
        ('Generated_Refine' if providers else evidence['base_session']) + ' +',
        *([] if evidence['base_session'] in STANDALONE_BASES else
          ['  sessions Lib CorresK AInvs']), '  theories','    '+names[-1],'']
    expected_root = '\n'.join(definitions)
    if _bytes(build,'root') != expected_root:
        raise ValueError('session build ROOT mismatch')
    impact=evidence.get('impact',{})
    if impact.get('verdict')!='pass' or impact.get('theory')!=graph['theory'] or impact.get('graph_revision')!=graph['revision']:
        raise ValueError('semantic impact binding mismatch')


def bind_seal(state, evidence, checker, *, export_scope=None):
    from pathlib import Path
    from regen.checker._runtime_io import freeze_evidence
    evidence = freeze_evidence(evidence)
    from regen.checker.deferred_audit import policy as resolve_audit_policy
    evidence.update(seal_evidence_version=3, audit_policy=resolve_audit_policy(vars(checker)),
                    complete_context_policy=resolve_complete_context_policy(vars(checker)), state_binding=state_binding(state),
                    imports=checker.imports(), base_session=checker.base_session,
                    import_all_previous=bool(getattr(checker, 'import_all_previous', False)),
                    dependency_receipts={})
    if any('direct' in b for b in state.get('context_provider_bindings', [])):
        evidence['provider_closure'] = state['context_provider_bindings']
    if export_scope is not None:
        from copy import deepcopy
        evidence.update(seal_evidence_version=4, export_scope=deepcopy(export_scope))
    paths = evidence['dependencies']['complete_theory_audit']['proof_dependency_paths']
    for key, locations in paths.items():
        raw = Path(locations['raw']).read_bytes()
        evidence['dependency_receipts'][key] = {
            'raw_content': raw.decode(), 'raw_sha256': hashlib.sha256(raw).hexdigest()}
    return evidence
