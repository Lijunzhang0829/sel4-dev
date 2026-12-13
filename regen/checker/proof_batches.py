"""Transactional same-theory proof batches; candidates are never accepted implicitly."""
from copy import deepcopy
import hashlib
import re

from regen.checker._runtime_io import digest, durable, freeze_evidence
from regen.checker.isabelle_node_checker import IsabelleChecker, declaration

MODE = 'file-planner-batch-v1'
UNSAFE = re.compile(
    r"\b(?:ML\w*|SML\w*|setup|local_setup|attribute_setup|method_setup|simproc_setup"
    r"|declaration|syntax_declaration|parse_translation|print_translation"
    r"|typed_print_translation|parse_ast_translation|print_ast_translation|token_translation"
    r"|oracle|axiomatization|axioms|sorry|oops|admit|tactic|raw_tactic|quick_and_dirty"
    r"|code_printing|code_reflect|export_code|use|external_file"
    r"|theory|context|locale|end|lemma|theorem|corollary|proposition|definition"
    r"|declare|lemmas|interpretation|global_interpretation|sublocale|schematic_goal"
    r"|notepad|experiment|syntax|translations|notation|bundle|unbundle)\b"
)
SKETCH_UNSAFE = re.compile(
    r"\b(?:ML\w*|SML\w*|setup|local_setup|attribute_setup|method_setup|simproc_setup"
    r"|declaration|syntax_declaration|parse_translation|print_translation"
    r"|typed_print_translation|parse_ast_translation|print_ast_translation|token_translation"
    r"|oracle|axiomatization|axioms|oops|admit|tactic|raw_tactic|quick_and_dirty"
    r"|code_printing|code_reflect|export_code|use|external_file"
    r"|theory|locale|definition|declare|lemmas|global_interpretation|sublocale"
    r"|notepad|experiment|syntax|translations|notation)\b"
)


class NativeEvidenceError(ValueError):
    """Trusted checker evidence failed binding; this is not a proof rejection."""

    failure_scope = 'trusted_audit_target'
    framework_blocked = True


def recoverable_native_watchdog(check):
    """A fresh response watchdog may be retried after its owned worker is gone.

    This is transport recovery metadata, never a native proof verdict. Legacy
    timeouts without a verified discard remain blocked at the caller boundary.
    """
    recovery = check.get('native_recovery', {})
    return (check.get('verdict') == 'infrastructure_error'
            and check.get('timeout_scope') == 'candidate-watchdog'
            and check.get('native_failure_stage') == 'candidate-response-watchdog'
            and check.get('returncode') == 124 and check.get('timed_out') is True
            and isinstance(recovery, dict)
            and recovery.get('policy') == 'discard-worker-rebuild-committed-prefix-v1'
            and recovery.get('retryable') is True
            and recovery.get('worker_discarded') is True
            and recovery.get('pending_discarded') is True
            and recovery.get('native_response_received') is False
            and isinstance(check.get('prefix_sha256'), str)
            and re.fullmatch(r'[0-9a-f]{64}', check['prefix_sha256']) is not None
            and recovery.get('prefix_sha256') == check['prefix_sha256'])


def classify_native_failure(result):
    """Separate a missing native response / native I/O failure from proof RED.

    An ML-reported candidate execution deadline remains proof feedback. A host
    watchdog without a response has not established a native candidate verdict.
    The receipt is descriptive metadata, so preserve its original source/log
    binding while updating its failure classification alongside the result.
    """
    diagnostic = result.get('diagnostic', '')
    failure_class = result.get('failure_class')
    stage = None
    if result.get('timeout_scope') == 'candidate-watchdog':
        stage = 'candidate-response-watchdog'
    elif result.get('timeout_scope') == 'prefix-startup':
        stage = 'prefix-startup-or-alignment'
    elif (failure_class in {'resource_exhausted', 'stack_exhausted', 'native_interrupt'}
          or result.get('verdict') == 'undetermined'):
        stage = failure_class or 'resource-exhausted'
    elif (isinstance(diagnostic, str) and result.get('verdict') != 'green'
          and re.search(r'\bexception\s+(?:Io\s*\{|SysErr\s*\()', diagnostic)):
        stage = 'native-io'
    if stage is not None or result.get('verdict') == 'infrastructure_error':
        scope = result.get('failure_scope')
        result.update(verdict='infrastructure_error',
                      failure_scope=scope if scope and scope != 'candidate' else 'native_preparation',
                      framework_blocked=True)
        if stage is not None:
            result['native_failure_stage'] = stage
        if isinstance(result.get('native_receipt'), dict):
            result['native_receipt']['verdict'] = 'infrastructure_error'
        if recoverable_native_watchdog(result):
            result.update(framework_blocked=False, retryable=True, worker_discarded=True)
    return result


def _raise_clean_native_recovery(error, worker, prefix_source, directory, result):
    """Requeue only typed process loss or a trusted prefix startup timeout.

    Candidate watchdogs already return model-visible recovery feedback below.
    Native ERROR/TIMEOUT responses, generic I/O and malformed audit evidence do
    not enter this path. The committed prefix is evidence, never a candidate.
    """
    from uuid import uuid4
    from regen.checker.check_tasks import (NativeCleanupError,
        NativeWorkerUnavailable, RecoverableNativePreparationError)
    process_loss = isinstance(error, NativeWorkerUnavailable)
    prefix_timeout = (isinstance(error, TimeoutError)
                      and getattr(error, 'timeout_scope', None) == 'prefix-startup')
    if not (process_loss or prefix_timeout):
        return
    if worker is None or getattr(worker, 'closed', False) is not True:
        raise NativeCleanupError('native recovery requires confirmed worker disposal') from error
    waiting = getattr(error, 'waiting_for', 'ready')
    if (worker.root / waiting).exists():
        # A response published during cleanup is not missing-response evidence.
        return
    directory.mkdir(parents=True, exist_ok=True)
    prefix = directory/'committed-prefix.thy'
    prefix.write_text(prefix_source)
    recovery = {'policy':RecoverableNativePreparationError.policy,
        'incident_id':uuid4().hex, 'kind':'worker_exit' if process_loss else 'prefix_timeout',
        'stage':result.get('native_failure_stage', 'prefix-startup-or-alignment'),
        'worker':worker.name, 'waiting_for':waiting, 'worker_discarded':True,
        'pending_discarded':True, 'native_response_received':False,
        'prefix_sha256':result['prefix_sha256'], 'prefix_source_path':str(prefix.resolve()),
        'prefix_source_sha256':hashlib.sha256(prefix.read_bytes()).hexdigest()}
    receipt = directory/'native-recovery.json'
    durable(receipt, recovery, immutable=True)
    raise RecoverableNativePreparationError(str(error), receipt_path=receipt,
        receipt_sha256=hashlib.sha256(receipt.read_bytes()).hexdigest()) from error


def _scrub_isabelle_text(text):
    """Strip Isabelle comments, strings, cartouches, verbatim blocks and backticks.

    Cartouches (\\<open> ... \\<close> and ‹...›), verbatim blocks ({* ... *}),
    and backtick quotations (`...`) are lexed as opaque tokens so quotes inside
    them can never desynchronize outer string scanning.
    """
    if not isinstance(text, str):
        raise ValueError('proof text must be a string')
    out = []
    i = 0
    n = len(text)
    comment_depth = 0
    cartouche_depth = 0
    verbatim = False
    backtick = False
    quoted = False
    while i < n:
        if comment_depth:
            if text.startswith('(*', i):
                comment_depth += 1
                i += 2
            elif text.startswith('*)', i):
                comment_depth -= 1
                i += 2
            else:
                i += 1
        elif cartouche_depth:
            if text.startswith('\\<open>', i):
                cartouche_depth += 1
                i += 7
            elif text[i] == '\u2039':
                cartouche_depth += 1
                i += 1
            elif text.startswith('\\<close>', i):
                cartouche_depth -= 1
                if cartouche_depth == 0:
                    out.append(' ')
                i += 8
            elif text[i] == '\u203a':
                cartouche_depth -= 1
                if cartouche_depth == 0:
                    out.append(' ')
                i += 1
            else:
                i += 1
        elif verbatim:
            if text.startswith('*}', i):
                verbatim = False
                out.append(' ')
                i += 2
            else:
                i += 1
        elif backtick:
            if text[i] == '\\' and i + 1 < n:
                i += 2
            elif text[i] == '`':
                backtick = False
                out.append(' ')
                i += 1
            else:
                i += 1
        elif quoted:
            if text[i] == '\\':
                i += 2
            elif text[i] == '"':
                quoted = False
                out.append('"')
                i += 1
            else:
                i += 1
        elif text.startswith('(*', i):
            comment_depth = 1
            out.append(' ')
            i += 2
        elif text.startswith('*)', i):
            raise ValueError('unmatched closing comment in proof text')
        elif text.startswith('\\<open>', i):
            cartouche_depth = 1
            out.append(' ')
            i += 7
        elif text[i] == '\u2039':
            cartouche_depth = 1
            out.append(' ')
            i += 1
        elif text.startswith('\\<close>', i) or text[i] == '\u203a':
            raise ValueError('unmatched closing cartouche in proof text')
        elif text.startswith('{*', i):
            verbatim = True
            out.append(' ')
            i += 2
        elif text.startswith('*}', i):
            raise ValueError('unmatched closing verbatim block in proof text')
        elif text[i] == '`':
            backtick = True
            out.append(' ')
            i += 1
        elif text[i] == '"':
            quoted = True
            out.append('"')
            i += 1
        else:
            out.append(text[i])
            i += 1
    if comment_depth or cartouche_depth or verbatim or backtick or quoted:
        raise ValueError('unclosed proof comment, cartouche, or string')
    scrubbed = ''.join(out)
    # Isabelle's `use facts in method` combinator inside method parentheses is
    # not the top-level file-loading command `use`. Legacy certified proofs use
    # this syntax; keep top-level occurrences forbidden.
    chars = list(scrubbed)
    for match in re.finditer(r"\buse\b", scrubbed):
        before = scrubbed[:match.start()]
        if before.count('(') > before.count(')'):
            chars[match.start():match.end()] = ' ' * (match.end() - match.start())
    return ''.join(chars)


def _safe_text(text, *, statement=False):
    # Ignore quoted terms/cartouches: command words inside propositions are
    # harmless, while raw ML/tactic/declaration commands outside remain visible.
    scrubbed = _scrub_isabelle_text(text)
    if statement:
        scrubbed = re.sub(r'^\s*(?:lemma|theorem|corollary|proposition)\b', '', scrubbed, count=1)
    if UNSAFE.search(scrubbed):
        raise ValueError('batch contains an unsafe command')


def _safe_sketch_text(text):
    """Validate sketch delta text before executing in a persistent worker."""
    scrubbed = _scrub_isabelle_text(text)
    if SKETCH_UNSAFE.search(scrubbed):
        raise ValueError('sketch contains an unsafe command')


def _standalone_graph_payload_sha256(graph):
    return digest({k: v for k, v in graph.items() if k != 'graph_payload_sha256'})


def _standalone_assert_green_nodes_unchanged(old_graph, new_graph, proved_ids):
    old_by_id = {n['id']: n for n in old_graph.get('nodes', [])}
    new_by_id = {n['id']: n for n in new_graph.get('nodes', [])}
    semantic_keys = ('id', 'name', 'role', 'statement', 'context', 'dependencies')
    for nid in proved_ids:
        if nid not in old_by_id or nid not in new_by_id:
            raise ValueError('accepted GREEN node missing: ' + str(nid))
        before = {k: old_by_id[nid].get(k) for k in semantic_keys}
        after = {k: new_by_id[nid].get(k) for k in semantic_keys}
        if before != after:
            raise ValueError('accepted GREEN node changed: ' + str(nid))


def _standalone_build_graph(package, plan, *, run_id, revision):
    raw_contracts = package.get(
        'contracts',
        [n for n in package.get('nodes', []) if n.get('role') == 'contract'],
    )
    nodes = []
    for contract in raw_contracts:
        item = deepcopy(contract)
        item.setdefault('role', 'contract')
        cid = item['id']
        if cid in plan.get('contract_dependencies', {}):
            item['dependencies'] = deepcopy(plan['contract_dependencies'][cid])
        else:
            item.setdefault('dependencies', [])
        if cid in plan.get('contract_strategies', {}):
            item['strategy'] = deepcopy(plan['contract_strategies'][cid])
        item.setdefault('context', [])
        nodes.append(item)
    for node in plan.get('generated_nodes', []):
        item = deepcopy(node)
        item.setdefault('dependencies', [])
        item.setdefault('context', [])
        nodes.append(item)
    by_id = {}
    for node in nodes:
        nid = node.get('id')
        if not isinstance(nid, str) or not nid or nid in by_id:
            raise ValueError('duplicate or invalid graph node id: ' + repr(nid))
        by_id[nid] = node
    in_degree = {}
    dependents = {nid: [] for nid in by_id}
    for nid, node in by_id.items():
        deps = node.get('dependencies', [])
        for dep in deps:
            if dep not in by_id:
                raise ValueError(f'unknown graph dependency {dep!r} referenced by {nid!r}')
            dependents[dep].append(nid)
        in_degree[nid] = len(set(deps))
    order = []
    ready = [nid for nid in by_id if in_degree[nid] == 0]
    while ready:
        current = ready.pop(0)
        order.append(current)
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
    if len(order) != len(by_id):
        raise ValueError('cyclic proof graph dependencies')
    return {
        'run_id': run_id,
        'revision': revision,
        'theory': package.get('theory', ''),
        'file_slot': package.get('file_slot', ''),
        'nodes': nodes,
        'execution_order': order,
        'contract_routes': deepcopy(plan.get('contract_routes', {})),
    }


def _standalone_node_results(old, candidate, evidence):
    check = evidence.get('check') or {}
    new = [k for k in candidate.get('accepted_order', []) if k not in old.get('proofs', {})]
    log = check.get('log_content', '')
    started = re.findall(r'^REGEN_NODE (.+)$', log, re.M)
    ended = set(re.findall(r'^REGEN_TIMING_END (\S+) ', log, re.M))
    failed = next((k for k in reversed(started) if k in new and k not in ended), None)
    graph_failed = (
        evidence.get('graph_check') is not None
        and evidence['graph_check'].get('verdict') != 'green'
    )
    results = []
    for key in new:
        status = (
            'not_checked' if check.get('failure_scope') == 'native_preparation' else
            'undetermined' if check.get('verdict') == 'undetermined' else
            'audited_green' if check.get('verdict') == 'green' else
            'declaration_rejected' if graph_failed else
            'completed_uncommitted' if key in ended else
            'failed' if key == failed else
            'not_reached' if failed and key not in started else 'unknown'
        )
        results.append({
            'node_id': key,
            'status': status,
            'accepted': False,
            'notice': 'Only an entirely GREEN batch may be committed. Completed commands are not independent proof audit.',
        })
    return results


def _planning_graph_helpers():
    try:
        from regen.planning.proof_graph import (
            build_graph, assert_green_nodes_unchanged, graph_payload_sha256,
        )
        return build_graph, assert_green_nodes_unchanged, graph_payload_sha256
    except ImportError:
        return (
            _standalone_build_graph,
            _standalone_assert_green_nodes_unchanged,
            _standalone_graph_payload_sha256,
        )


def _resolve_node_results(old, candidate, evidence):
    try:
        from regen.planning.batch_routes import node_results
    except ImportError:
        node_results = _standalone_node_results
    return node_results(old, candidate, evidence)



def prepare_batch(package, state, proposal):
    """Apply a graph PATCH and proof map to an isolated prospective state.

    graph.generated_nodes upserts noncontracts; delete_node_ids removes them.
    contract_dependencies/strategies/routes are partial mappings. No mutation of
    state occurs and this function alone confers no GREEN status.
    """
    if not isinstance(proposal, dict):
        raise ValueError('batch proposal must be an object')
    if not isinstance(proposal.get('reason', ''), str):
        raise ValueError('batch reason must be a string')
    if state['status'] in {'sealed', 'retired'}:
        raise ValueError('terminal theory is immutable')
    if set(proposal) - {'graph', 'proofs', 'reason'}:
        raise ValueError('unknown batch proposal fields')
    patch = proposal.get('graph', {})
    if not isinstance(patch, dict):
        raise ValueError('graph patch must be an object')
    for field in ('contract_dependencies', 'contract_strategies', 'contract_routes'):
        if not isinstance(patch.get(field, {}), dict):
            raise ValueError(field + ' must be an object')
    if not isinstance(patch.get('delete_node_ids', []), list) or not all(
            isinstance(key, str) for key in patch.get('delete_node_ids', [])):
        raise ValueError('delete_node_ids must be a list of IDs')
    if not isinstance(patch.get('generated_nodes', []), list) or not all(
            isinstance(node, dict) for node in patch.get('generated_nodes', [])):
        raise ValueError('generated_nodes must be a list of objects')
    if set(patch) - {'generated_nodes', 'delete_node_ids', 'contract_dependencies', 'contract_strategies', 'contract_routes'}:
        raise ValueError('unknown graph patch fields')
    old = state['graph']
    generated = {n['id']: deepcopy(n) for n in old['nodes'] if n['role'] != 'contract'}
    removed = patch.get('delete_node_ids', [])
    if removed and not proposal.get('reason', '').strip():
        raise ValueError('deletion requires a reason')
    for key in removed:
        if key not in generated:
            raise ValueError('only existing generated nodes may be deleted')
        del generated[key]
    updates = patch.get('generated_nodes', [])
    if len({n['id'] for n in updates}) != len(updates):
        raise ValueError('duplicate generated node updates')
    for node in updates:
        if node['role'] == 'contract' or node['id'] in removed:
            raise ValueError('invalid generated node update')
        if not isinstance(node['statement'], str):
            raise ValueError('generated statement must be a string')
        _safe_text(node['statement'], statement=True)
        generated[node['id']] = deepcopy(node)
    contracts = {n['id']: n for n in old['nodes'] if n['role'] == 'contract'}
    plan = {'generated_nodes': list(generated.values())}
    for field, value in [('contract_dependencies', 'dependencies'), ('contract_strategies', 'strategy')]:
        if set(patch.get(field, {})) - contracts.keys():
            raise ValueError('unknown fixed contract in graph patch')
        plan[field] = {key: deepcopy(n.get(value, [] if value == 'dependencies' else '')) for key, n in contracts.items()}
        plan[field].update(deepcopy(patch.get(field, {})))
    plan['contract_routes'] = {**old.get('contract_routes', {}), **patch.get('contract_routes', {})}
    build_graph, assert_green_nodes_unchanged, graph_payload_sha256 = _planning_graph_helpers()
    graph = build_graph(package, plan, run_id=old['run_id'], revision=old['revision'] + 1)
    assert_green_nodes_unchanged(old, graph, set(state['proofs']))
    incoming = proposal.get('proofs', {})
    nodes = {n['id']: n for n in graph['nodes']}
    if not isinstance(incoming, dict) or set(incoming) - nodes.keys():
        raise ValueError('proof map contains unknown nodes')
    if set(incoming) & state['proofs'].keys():
        raise ValueError('accepted proofs may not be replaced')
    proofs = deepcopy(state['proofs'])
    order = list(state['accepted_order'])
    for key in graph['execution_order']:
        if key not in incoming:
            continue
        if not isinstance(incoming[key], str) or not incoming[key].strip():
            raise ValueError('empty/non-string proof')
        _safe_text(incoming[key])
        declaration(nodes[key], incoming[key])  # reject admission/command injection
        if not set(nodes[key]['dependencies']) <= proofs.keys():
            raise ValueError(f'unproved batch prerequisite: {key}')
        proofs[key] = incoming[key]
        order.append(key)
    graph.update(context_policy='committed-prefix-v1', accepted_order=order,
                 initial_graph_owner='File Planner', runtime_graph_owner='File Planner',
                 execution_mode=MODE)
    graph['graph_payload_sha256'] = graph_payload_sha256(graph)
    candidate = deepcopy(state)
    candidate.update(graph=graph, proofs=proofs, accepted_order=order)
    return candidate


def _binding(state):
    return digest({k: state[k] for k in ('graph', 'proofs', 'accepted_order')})


def _render(graph, proofs, imports, label, *, base_session='Semantic_Base'):
    # Reuse the authoritative declaration/context renderer without subprocesses.
    renderer = object.__new__(IsabelleChecker)
    renderer.imports = lambda: imports
    renderer.base_session = base_session
    return renderer._source(graph, proofs, theory_name=label, diagnostic_markers=True)


def _declarations(state):
    return {n['id']: (n['name'], n['statement'], n.get('context', [])) for n in state['graph']['nodes']}


def _batch_declaration_coverage(old, new):
    """Native proof source can certify changed declarations only when it proves them."""
    before, after = _declarations(old), _declarations(new)
    changed = {key for key, value in after.items() if before.get(key) != value}
    additions = set(new['proofs']) - set(old['proofs'])
    if before == after or not additions or not changed <= additions:
        return None
    return {'scheme':'proof-batch-declarations-v1', 'changed_ids':sorted(changed),
            'declarations_sha256':digest(after)}


from regen.checker.check_executor import native_operation


def check_declarations(checker, index):
    """Use the document checker API, keeping old checker adapters replayable."""
    method = getattr(checker, 'check_declarations', None)
    if index.get('declaration_index_version') == 1 and callable(method):
        return classify_native_failure(method(index))
    return classify_native_failure(checker.check_graph(index))


def _batch_timeout_evidence(timeout_result, checker, old, candidate):
    imports = checker.imports()
    frozen_check = freeze_evidence(timeout_result)
    evidence = {
        'schema_version': 1,
        'old_binding': _binding(old),
        'new_binding': _binding(candidate),
        'graph_check': None,
        'imports': imports,
        'base_session': getattr(checker, 'base_session', 'Semantic_Base'),
        'label': 'Batch_Check_' + digest(imports)[:16],
        'check': frozen_check,
    }
    evidence['node_results'] = _resolve_node_results(old, candidate, evidence)
    return evidence


@native_operation(on_timeout=_batch_timeout_evidence)
def check_batch(checker, old, candidate):
    """Check every declaration, then all accepted and proposed proofs in one run.

    Declaration checks are not proof evidence. Failed batches return evidence
    for feedback but validate_batch_commit will reject them.
    """
    coverage = _batch_declaration_coverage(old, candidate)
    graph_check = (freeze_evidence(check_declarations(checker, candidate['graph']))
                   if _declarations(old) != _declarations(candidate) and coverage is None else None)
    base_session = getattr(checker, 'base_session', 'Semantic_Base')
    evidence = {'schema_version': 1, 'old_binding': _binding(old),
                'new_binding': _binding(candidate), 'graph_check': graph_check,
                'imports': checker.imports(), 'base_session': base_session,
                'label': 'Batch_Check_' + digest(checker.imports())[:16]}
    if coverage is not None:
        evidence['declaration_coverage'] = coverage
    additions = set(candidate['proofs']) - set(old['proofs'])
    if graph_check is not None and graph_check.get('verdict') != 'green':
        evidence['check'] = graph_check
        evidence['node_results'] = _resolve_node_results(old, candidate, evidence)
        return evidence
    if additions:
        import time
        batch_started = time.monotonic()
        candidate_timeout = getattr(checker, 'batch_candidate_timeout', 300)
        source = _render(candidate['graph'], candidate['proofs'], evidence['imports'],
                         evidence['label'], base_session=base_session)
        result = None
        if getattr(checker, 'batch_incremental', False):
            from regen.checker.batch_checker import BatchWorker, body
            import time
            started = time.monotonic()
            # Input validation is not an infrastructure failure and must never
            # be hidden by a worker recovery classification.
            for node in candidate['graph']['nodes']:
                if node['id'] in candidate['proofs']:
                    _safe_text(node['statement'], statement=True)
                    _safe_text(candidate['proofs'][node['id']])
            prefix_source = _render(old['graph'], old['proofs'], evidence['imports'],
                                    evidence['label'], base_session=base_session)
            failure_stage = 'prefix-startup-or-alignment'
            candidate_worker = None
            try:
                worker = getattr(checker, '_batch_worker', None)
                if (worker is None or worker.closed or worker.process.poll() is not None
                        or worker.imports != evidence['imports']
                        or not worker.can_align(body(prefix_source))):
                    if worker is not None:
                        worker.close()
                    names = {n['id']: n['name'] for n in old['graph']['nodes']}
                    checker._batch_worker = None
                    worker = BatchWorker(checker, prefix_source,
                        [names[k] for k in old['accepted_order']], evidence['imports'])
                    checker._batch_worker = worker
                worker.align(body(prefix_source))
                prepare_ms = round((time.monotonic()-started)*1000)
                names = {n['id']:n['name'] for n in candidate['graph']['nodes']}
                failure_stage = 'candidate-execution-or-audit-transport'
                candidate_started = time.monotonic()
                candidate_worker = worker
                result = worker.check_batch(source,
                    [names[k] for k in candidate['accepted_order'] if k in additions])
                result['candidate_execution_ms'] = round((time.monotonic()-candidate_started)*1000)
                result['prefix_prepare_ms'] = prepare_ms
                result['execution_wall_ms'] = round((time.monotonic()-started)*1000)
                receipt = result.get('native_receipt')
                if receipt is not None:
                    receipt['prefix_prepare_ms'] = prepare_ms
                    receipt['candidate_execution_ms'] = result['candidate_execution_ms']
                    receipt['wall_ms'] = result['execution_wall_ms']
            except TimeoutError as error:
                worker = getattr(checker, '_batch_worker', None) or getattr(error, 'native_worker', None)
                if worker is not None:
                    try:
                        worker.close()
                    except Exception as cleanup_error:
                        from regen.checker.check_tasks import NativeCleanupError
                        raise NativeCleanupError('native timeout worker cleanup failed: ' + str(cleanup_error)) from cleanup_error
                checker._batch_worker = None
                path = checker.work_dir / (evidence['label'] + '_startup_timeout.thy')
                path.write_text(source)
                log = path.with_suffix('.log')
                log.write_text(getattr(error, 'worker_log', '') + '\n' + str(error))
                scope = getattr(error, 'timeout_scope', 'prefix-startup')
                result = {'verdict':'infrastructure_error' if scope == 'prefix-startup' else 'red',
                    'failure_scope':'native_preparation' if scope == 'prefix-startup' else 'candidate',
                    'returncode':124, 'timed_out':True,
                    'diagnostic':str(error), 'source':str(path), 'log':str(log),
                    'timeout_scope':getattr(error, 'timeout_scope', 'prefix-startup'),
                    'timeout_seconds':getattr(error, 'timeout_seconds', checker.timeout),
                    'wall_ms':round((time.monotonic()-started)*1000),
                    'incremental':'audited-batch-worker-v1',
                    'check_scope':'committed-prefix-and-incremental-batch',
                    'prefix_sha256':hashlib.sha256(body(prefix_source).encode()).hexdigest(),
                    'delta_sha256':hashlib.sha256(body(source)[len(body(prefix_source)):].encode()).hexdigest()}
                if scope == 'prefix-startup':
                    from uuid import uuid4
                    directory = checker.work_dir/('incremental-failure-' + uuid4().hex)
                    directory.mkdir()
                    durable(directory/'failure.json', freeze_evidence(result), immutable=True)
                    _raise_clean_native_recovery(error, worker, prefix_source, directory, result)
            except (RuntimeError, OSError, ValueError) as error:
                # A failed incremental transport is not a mathematical RED.
                # Running the full prefix cold under the delta's candidate
                # deadline changes the check contract and can fabricate a
                # proof timeout. Preserve evidence and let the existing
                # NativePreparationError boundary pause for infrastructure.
                from uuid import uuid4
                from regen.checker.check_tasks import NativePreparationError, NativeCleanupError
                worker = getattr(checker, '_batch_worker', None) or getattr(error, 'native_worker', None)
                if isinstance(error, NativeCleanupError):
                    # Construction may fail before assigning _batch_worker.
                    # Preserve the owner for final cleanup and pause; never
                    # demote uncertain disposal to ordinary proof feedback.
                    checker._batch_worker = worker
                    raise
                native_log = getattr(error, 'worker_log', '')
                worker_root = getattr(worker, 'root', None)
                log_error = None
                if not native_log and worker_root is not None:
                    try:
                        native_log = (worker_root/'worker.log').read_text()
                    except OSError as read_error:
                        log_error = str(read_error)
                # Cleanup must run even when disk exhaustion prevents saving a
                # receipt. Failed cleanup retains the owned worker for retry.
                cleanup_error = None
                if worker is not None:
                    worker.pending = None
                    try:
                        worker.close()
                    except Exception as close_error:
                        cleanup_error = close_error
                    else:
                        checker._batch_worker = None
                else:
                    checker._batch_worker = None
                directory = checker.work_dir / ('incremental-failure-' + uuid4().hex)
                path, log = directory/'candidate.thy', directory/'native.log'
                result = {'verdict':'infrastructure_error', 'failure_scope':'native_preparation',
                    'native_failure_stage':failure_stage, 'error_type':type(error).__name__,
                    'returncode':1, 'timed_out':False, 'diagnostic':str(error),
                    'source':str(path), 'log':str(log), 'native_log_read_error':log_error,
                    'wall_ms':round((time.monotonic()-started)*1000),
                    'incremental':'audited-batch-worker-v1',
                    'check_scope':'committed-prefix-and-incremental-batch',
                    'prefix_sha256':hashlib.sha256(body(prefix_source).encode()).hexdigest(),
                    'delta_sha256':hashlib.sha256(body(source)[len(body(prefix_source)):].encode()).hexdigest()}
                try:
                    directory.mkdir()
                    path.write_text(source)
                    log.write_text(native_log + '\n' + type(error).__name__ + ': ' + str(error))
                    durable(directory/'failure.json', freeze_evidence(result), immutable=True)
                    if cleanup_error is not None:
                        durable(directory/'cleanup-failure.json', {
                            'error_type':type(cleanup_error).__name__, 'message':str(cleanup_error)}, immutable=True)
                except OSError as receipt_error:
                    from regen.checker.check_tasks import NativeCleanupError
                    kind = NativeCleanupError if cleanup_error is not None else NativePreparationError
                    failure = kind(str(error) + '; cannot save infrastructure evidence: ' + str(receipt_error))
                    if cleanup_error is not None:
                        failure.add_note('worker cleanup failed: ' + str(cleanup_error))
                    raise failure from receipt_error
                if cleanup_error is not None:
                    from regen.checker.check_tasks import NativeCleanupError
                    failure = NativeCleanupError(str(error) + '; worker cleanup failed: ' + str(cleanup_error))
                    failure.add_note('incremental failure evidence: ' + str(directory/'failure.json'))
                    raise failure from cleanup_error
                _raise_clean_native_recovery(error, worker, prefix_source, directory, result)
            if (result.get('timeout_scope') == 'candidate-watchdog'
                    and candidate_worker is not None):
                # No Isabelle response means no mathematical verdict. Discard
                # this worker and all speculative state, then let the agent
                # decide whether/how to retry from the committed prefix. Never
                # replay the candidate automatically or fall back to a cold
                # check under a different deadline.
                from regen.checker.check_tasks import NativePreparationError
                prefix_hash = hashlib.sha256(body(prefix_source).encode()).hexdigest()
                if result.get('prefix_sha256') != prefix_hash:
                    raise NativeEvidenceError('watchdog recovery committed prefix mismatch')
                candidate_worker.pending = None
                try:
                    if not candidate_worker.closed:
                        candidate_worker.close()
                    if candidate_worker.closed is not True:
                        raise RuntimeError('worker close did not confirm disposal')
                except Exception as cleanup_error:
                    from regen.checker.check_tasks import NativeCleanupError
                    raise NativeCleanupError(
                        result.get('diagnostic', 'native response watchdog')
                        + '; worker cleanup failed: ' + str(cleanup_error)) from cleanup_error
                checker._batch_worker = None
                result['native_recovery'] = {
                    'policy': 'discard-worker-rebuild-committed-prefix-v1',
                    'retryable': True, 'worker_discarded': True,
                    'pending_discarded': True, 'native_response_received': False,
                    'prefix_sha256': prefix_hash,
                    'worker': getattr(candidate_worker, 'name', None),
                    'error_type': 'TimeoutError',
                    'notice': 'No native verdict was received. The attempt and draft are retained; '
                              'the failed worker and its unaccepted suffix were discarded. '
                              'Review the diagnostic and choose a new check explicitly; '
                              'the next check rebuilds only the committed GREEN prefix.'}
        if result is None:
            from regen.checker._runtime_io import emit_event
            from regen.checker.batch_checker import body
            from uuid import uuid4
            timing_prefix = _render(old['graph'], old['proofs'], evidence['imports'],
                                    evidence['label'], base_session=base_session)
            uid = 'cold-candidate:' + uuid4().hex
            native_binding = {
                'prefix_sha256':hashlib.sha256(body(timing_prefix).encode()).hexdigest(),
                'request_sha256':hashlib.sha256(source.encode()).hexdigest(),
                'action':'cold-candidate'}
            from regen.checker.check_protocol import enabled, NAME
            if enabled(checker):
                native_binding['check_protocol'] = NAME
            emit_event('native_request_started', request_id=uid, binding=native_binding)
            outcome = 'interrupted'
            try:
                result = checker._check(source, evidence['label'], timeout=candidate_timeout)
                outcome = 'timeout' if result.get('returncode') == 124 else 'completed'
            finally:
                emit_event('native_request_finished', request_id=uid, outcome=outcome)
            result['timed_out'] = result.get('returncode') == 124
            result['timeout_scope'] = ('total-check' if enabled(checker) else
                                      'cold-candidate-including-prefix') if result['timed_out'] else None
            if 'timeout_seconds' not in result or not enabled(checker):
                result['timeout_seconds'] = candidate_timeout
            result['check_scope'] = 'accepted-prefix-and-batch'
            result['incremental'] = False
        classify_native_failure(result)
        if result.get('native_receipt') is None:
            # Prefix startup and transport failures have no successful worker
            # transaction, but their saved diagnostic still needs a bound
            # receipt. This metadata cannot authorize GREEN acceptance.
            from pathlib import Path
            from regen.checker.native_check_receipt import native_check_receipt
            log_path = Path(result['log']) if result.get('log') else None
            if log_path is not None and log_path.is_file():
                result['native_receipt'] = native_check_receipt(
                    checker, result, source=source,
                    scope='committed-prefix-and-incremental-batch'
                        if result.get('incremental') else 'cold-full-theory',
                    log_text=log_path.read_bytes(),
                    prefix_sha256=result.get('prefix_sha256'),
                    delta_sha256=result.get('delta_sha256'),
                    prefix_prepare_ms=result.get('prefix_prepare_ms'),
                    candidate_execution_ms=result.get('candidate_execution_ms'))
        result['execution_wall_ms'] = round((time.monotonic()-batch_started)*1000)
        if result.get('native_receipt') is not None:
            result['native_receipt']['timeout_scope'] = result.get('timeout_scope')
            result['native_receipt']['timeout_seconds'] = result.get('timeout_seconds')
        evidence['check'] = freeze_evidence(result)
    else:
        # Declaration-only changes still need concrete native evidence for commit.
        if graph_check is None:
            graph_check = freeze_evidence(check_declarations(checker, candidate['graph']))
            evidence['graph_check'] = graph_check
        evidence['check'] = graph_check
    evidence['node_results'] = _resolve_node_results(old, candidate, evidence)
    return evidence


def _green(check):
    if check.get('verdict') != 'green' or check.get('returncode') != 0:
        raise ValueError('batch checker did not succeed')
    for key in ('source', 'log'):
        content = check.get(key + '_content')
        if not isinstance(content, str) or hashlib.sha256(content.encode()).hexdigest() != check.get(key + '_sha256'):
            raise ValueError('batch checker evidence bytes mismatch')
    if not check['source_content']:
        raise ValueError('empty checker source')


def validate_batch_commit(old, new, evidence):
    """Replay-time binding check; declaration/state invariants remain caller-owned."""
    if old is None or evidence.get('old_binding') != _binding(old) or evidence.get('new_binding') != _binding(new):
        raise ValueError('batch state binding mismatch')
    _, assert_green_nodes_unchanged, _ = _planning_graph_helpers()
    assert_green_nodes_unchanged(old['graph'], new['graph'], set(old['proofs']))
    if new['accepted_order'][:len(old['accepted_order'])] != old['accepted_order'] or any(new['proofs'].get(k) != v for k, v in old['proofs'].items()):
        raise ValueError('batch changed accepted prefix')
    graph_check = evidence.get('graph_check')
    coverage = evidence.get('declaration_coverage')
    if coverage is not None and (graph_check is not None
            or coverage != _batch_declaration_coverage(old, new)):
        raise ValueError('invalid proof-batch declaration coverage')
    base_session = evidence.get('base_session', 'Semantic_Base')
    if graph_check is not None:
        _green(graph_check)
        renderer = object.__new__(IsabelleChecker)
        renderer.imports = lambda: evidence['imports']
        renderer.base_session = base_session
        # Old document journals and checker adapters used Graph_Check labels.
        # Accept only exact renderings of the candidate for the allowed names;
        # this does not relax statement, context, imports or byte binding.
        index = new['graph']
        policy = graph_check.get('declaration_context_policy', 'isolated-v1')
        reuse_context = policy == 'arch-declarations-reuse-v1'
        if policy not in ('isolated-v1', 'arch-declarations-reuse-v1'):
            raise NativeEvidenceError('unsupported declaration checker context policy')
        if reuse_context:
            if index.get('declaration_index_version') != 1:
                raise NativeEvidenceError('declaration context reuse requires a document index')
            labels = [f"Declaration_Check_v{index['revision']}"]
        else:
            labels = [f"Graph_Check_v{index['revision']}"]
            if index.get('declaration_index_version') == 1:
                labels.append(f"Declaration_Check_v{index['revision']}")
        expected_sources = [renderer._source(index, {}, theory_name=label,
                            statements_only=True,
                            reuse_declaration_context=reuse_context) for label in labels]
        if graph_check['source_content'] not in expected_sources:
            raise NativeEvidenceError('declaration checker source mismatch')
    elif _declarations(old) != _declarations(new) and coverage is None:
        raise ValueError('changed declarations lack native evidence')
    _green(evidence['check'])
    additions = set(new['proofs']) - set(old['proofs'])
    if additions:
        source = _render(new['graph'], new['proofs'], evidence['imports'],
                         evidence['label'], base_session=base_session)
        if evidence['check']['source_content'] != source:
            raise ValueError('batch checker source does not exactly match candidate')
        from regen.checker.batch_audit import PROTOCOL, PROTOCOL_V2, PROTOCOL_V3, validate_native_audit
        protocol = evidence['check'].get('incremental')
        if protocol not in (None, False, 'audited-batch-worker-v1', PROTOCOL_V2, PROTOCOL_V3, PROTOCOL):
            raise ValueError('unsupported incremental batch evidence protocol')
        if protocol in ('audited-batch-worker-v1', PROTOCOL_V2, PROTOCOL_V3, PROTOCOL):
            from regen.checker.batch_checker import body
            prefix = body(_render(old['graph'], old['proofs'], evidence['imports'],
                                  evidence['label'], base_session=base_session))
            full = body(source)
            check = evidence['check']
            names = {n['id']:n['name'] for n in new['graph']['nodes']}
            expected = [names[k] for k in new['accepted_order'] if k in additions]
            if (not full.startswith(prefix)
                    or check.get('prefix_sha256') != hashlib.sha256(prefix.encode()).hexdigest()
                    or check.get('delta_sha256') != hashlib.sha256(full[len(prefix):].encode()).hexdigest()
                    or check.get('audited_facts') != expected):
                raise ValueError('incremental batch source/audit binding mismatch')
            if protocol in (PROTOCOL_V2, PROTOCOL_V3, PROTOCOL):
                expected_ver = {'audited-batch-worker-v2': '2', 'audited-batch-worker-v3': '3', PROTOCOL: '4'}[protocol]
                validate_native_audit(check, prefix=prefix, delta=full[len(prefix):],
                    names=expected, imports=evidence['imports'], label=evidence['label'],
                    expected_version=expected_ver)
            elif any('REGEN_BATCH_CLEAN '+name not in check['log_content'].splitlines() for name in expected):
                # Preserve historical v1 journal validation without promoting its logs to v2.
                raise ValueError('legacy incremental batch lacks audit markers')
    elif new['proofs'] != old['proofs']:
        raise ValueError('declaration-only batch changed proofs')
    seen = set()
    nodes = {n['id']: n for n in new['graph']['nodes']}
    for key in new['accepted_order']:
        if not set(nodes[key]['dependencies']) <= seen:
            raise ValueError('batch proof order violates prerequisites')
        seen.add(key)
