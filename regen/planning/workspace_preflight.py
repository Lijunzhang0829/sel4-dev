"""Native declaration preflight reusing IsabelleChecker scope-isolated rendering.

Each theory binds only its fixed base_import; suggested_imports never enter the
preflight header. Theories sharing base_import are checked together via
Planner_Preflight_All in one container boot, falling back to per-theory
IsabelleChecker.check_declarations() on failure to pinpoint failed_declaration_id.
"""
import hashlib
import json
from pathlib import Path
import threading

from regen.checker.isabelle_node_checker import IsabelleChecker
from regen.planning.catalog import validate_context_openers
from regen.planning.schema import PREFLIGHT_THEORY
from regen.preparation.checker_context import load_context


def _theory_declaration_index(payload, theory, *, revision=1):
    contracts = {c['contract_id']: c for c in payload['contracts']}
    nodes = []
    for cid in theory['contract_ids']:
        c = contracts[cid]
        nodes.append({
            'id': cid,
            'name': c['name'],
            'role': 'contract',
            'statement': c['exact_statement'],
            'context': list(c.get('contract_owned_context', [])),
            'dependencies': [],
            'consumers': [],
        })
    return {
        'schema_version': 1,
        'theory': theory['name'],
        'revision': revision,
        'nodes': nodes,
        'execution_order': [n['id'] for n in nodes],
        'declaration_index_version': 1,
    }


def render_preflight_sources(checker, payload, proposal, destination):
    """Render each theory via IsabelleChecker._source(..., statements_only=True)."""
    if any(t['name'] == PREFLIGHT_THEORY for t in proposal['theories']):
        raise ValueError(f'{PREFLIGHT_THEORY} is reserved for the native preflight entry point.')
    validate_context_openers(payload['contracts'])
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    indices = {}
    for theory in proposal['theories']:
        index = _theory_declaration_index(payload, theory)
        indices[theory['name']] = index
        text = checker._source(
            index,
            {},
            theory_name=theory['name'],
            statements_only=True,
            reuse_declaration_context=True,
        )
        (destination / (theory['name'] + '.thy')).write_text(text, encoding='utf-8')
    hub = (
        f'theory {PREFLIGHT_THEORY}\n'
        'imports ' + ' '.join(f'"{t["name"]}"' for t in proposal['theories']) + '\n'
        'begin\nend\n'
    )
    return hub, indices


def _make_readonly_checker(ctx, output, source, *, timeout, threads):
    checker = IsabelleChecker(
        output,
        source,
        image=ctx['image'],
        architecture=ctx['architecture'],
        timeout=timeout,
        generated_dir=output / 'unused-generated',
        heaps_dir=ctx['heaps'],
        l4v_dir=ctx['l4v'],
        semantic_workspace=ctx['semantic_workspace'],
        base_session=ctx['base_session'],
        base_import=ctx['base_import'],
        base_catalog=ctx['base_catalog'],
        isabelle_dir=ctx['isabelle'],
    )
    original = checker._command

    def readonly_command(*args, **kwargs):
        command = original(*args, **kwargs)
        from regen.checker.native_runtime import process_tool
        at = command.index(process_tool(checker)) + 1
        from regen.checker.check_executor import CURRENT_RESOURCES
        if CURRENT_RESOURCES.get() is None:
            command[at:at] = ['-o', 'threads=' + str(threads)]
        return [
            s + ',readonly' if s.startswith('type=bind,') and s.endswith('dst=/root/.isabelle/heaps') else s
            for s in command
        ]

    checker._command = readonly_command
    return checker


def native_checker(dataset, timeout=900, *, threads=4):
    if type(threads) is not int or threads < 1:
        raise ValueError('preflight threads must be positive')
    ctx = load_context(Path(dataset))
    active = set()
    active_lock = threading.Lock()
    aborted = threading.Event()

    def abort():
        aborted.set()
        with active_lock:
            executors = list(active)
        from regen.checker.check_executor import _raise_cleanup_errors
        errors = []
        for executor in executors:
            try:
                executor.close()
            except BaseException as error:
                errors.append(error)
        _raise_cleanup_errors(errors)

    def execute(payload, proposal, output):
        output = Path(output)
        source = output / 'source'
        checker = _make_readonly_checker(ctx, output, source, timeout=timeout, threads=threads)
        hub, indices = render_preflight_sources(checker, payload, proposal, source)
        result = checker._check(hub, PREFLIGHT_THEORY)
        failed_theory = None
        failed_declaration_id = None
        diagnostic = result.get('diagnostic', '')
        if result['verdict'] != 'green':
            for tname, index in indices.items():
                probe_dir = output / 'localize' / tname
                probe_checker = _make_readonly_checker(
                    ctx, probe_dir, probe_dir / 'source', timeout=timeout, threads=threads
                )
                probe = probe_checker.check_declarations(index)
                if probe.get('verdict') != 'green':
                    failed_theory = tname
                    failed_declaration_id = probe.get('failed_declaration_id')
                    diagnostic = probe.get('diagnostic', diagnostic)
                    break
        return {
            'valid': result['verdict'] == 'green',
            'returncode': result['returncode'],
            'diagnostic': diagnostic,
            'failed_theory': failed_theory,
            'failed_declaration_id': failed_declaration_id,
            'statements_only': True,
            'proved_contracts': 0,
            'checker_context_id': ctx['checker_context_id'],
            'proposal_sha256': hashlib.sha256(
                json.dumps(proposal, sort_keys=True).encode()
            ).hexdigest(),
            'source_sha256': {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(source.glob('*.thy'))
            },
            'log_sha256': hashlib.sha256(Path(result['log']).read_bytes()).hexdigest(),
        }

    def check(payload, proposal, output):
        from regen.checker._runtime_io import digest
        from regen.checker.check_executor import CURRENT_RESOURCES, CheckExecutor, NativeResources
        resources = CURRENT_RESOURCES.get()
        owned = resources is None
        resources = resources or NativeResources(1, threads, 1)
        marker = CURRENT_RESOURCES.set(resources)
        executor = None
        try:
            executor = CheckExecutor(Path(output) / 'native-task', workers=1)
            with active_lock:
                if aborted.is_set():
                    raise RuntimeError('repository planning preflight owner aborted')
                active.add(executor)
            task = executor.submit(
                kind='preflight',
                theory=PREFLIGHT_THEORY,
                binding={
                    'checker_context_id': ctx['checker_context_id'],
                    'payload_sha256': digest(payload),
                },
                request={'proposal': proposal},
                execute=lambda _: execute(payload, proposal, output),
            )
            while task['status'] not in {'completed', 'cancelled', 'error', 'interrupted'}:
                task = executor.wait([task['task_id']], timeout=30)[0]
            if task['status'] != 'completed':
                raise RuntimeError('native preflight ' + task['status'] + ': ' + task.get('diagnostic', ''))
            return task['result']
        finally:
            try:
                if executor is not None:
                    executor.close()
            finally:
                with active_lock:
                    active.discard(executor)
                try:
                    if owned:
                        resources.close()
                finally:
                    CURRENT_RESOURCES.reset(marker)

    check.identity = {
        'checker_context_id': ctx['checker_context_id'],
        'base_import': ctx['base_import'],
        'timeout_seconds': timeout,
        'threads': threads,
        'context_assets': ctx,
    }
    check.abort = abort
    return check
