"""One-time Initial Organization Agent in a filesystem-isolated Docker worker."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time

from regen.infrastructure.audited_llm import model_settings
from regen.infrastructure.model_isolation import ModelIsolation
from regen.infrastructure.private_auth_home import clean_codex_home
from regen.planning.schema import SCHEMA_VERSION
from regen.planning.workspace_harness import WorkspaceHarness, save
from regen.planning.workspace_preflight import native_checker
from regen.preparation.refine_campaign import write_immutable_json

ALLOWED_EVENTS = {'reasoning', 'agent_message', 'error', 'command_execution', 'file_change', 'todo_list'}


def instruction(payload, *, contract_file_access=False, catalog_file_access=False, page_limit=24):
    ownership = (
        'Original theory names are reference metadata; choose a clean initial grouping freely.'
        if payload.get('contract_visibility') == 'source-theory-visible-v1'
        else 'Original theory attribution is deliberately absent. Do not attempt to reconstruct it.'
    )
    input_note = (
        'Compact catalog cards and exact declarations are available through `/tool.py` '
        '(or `/input` files when mounted).'
        if (contract_file_access or catalog_file_access)
        else 'Browse the compact catalog in pages and inspect exact declarations via `/tool.py`. '
             'Full unpaged catalog/contract dumps are not mounted in `/input`.'
    )
    return f"""You are the one-time Initial Organization Agent for a formal verification repository.
{ownership}
{input_note}

Your task is to choose a sensible initial Theory grouping for the fixed Specs before proof construction begins:
- Co-locate Specs that share similar semantic context (types, locale/context blocks, model invariants) OR direct model/specification relationships (shared operations, helper abstractions, interface boundaries). Satisfying either criterion suffices.
- Both a single Theory and multiple Theories are valid outputs. Do not split artificially just to hit a target count, and do not try to predict a complete proof-dependency DAG, helper lemmas, or execution priority.
- Pagination controls reading batch size only; never treat a page as a Theory boundary. Specs discovered on later pages can be added to any existing Theory in your draft.

Maintain `/workspace/plan.json` incrementally and record observations in `/workspace/NOTES.md`.
Schema for `/workspace/plan.json`:
{{
  "schema_version": {SCHEMA_VERSION},
  "theories": [
    {{
      "name": "Valid_Isabelle_Identifier",
      "rationale": "One concise sentence explaining why these Specs belong together",
      "contract_ids": ["C0001", "C0005"],
      "suggested_imports": []
    }}
  ]
}}

Use `/tool.py` to browse, inspect, check draft status, preflight, and submit:
  python /tool.py catalog --offset 0 --limit {page_limit}
  python /tool.py catalog --identifier OPERATION_OR_CONCEPT --limit {page_limit}
  python /tool.py catalog --context CTX_01 --limit {page_limit}
  python /tool.py catalog --unassigned --plan plan.json --limit {page_limit}
  python /tool.py context CTX_01
  python /tool.py contracts C0001 C0002
  python /tool.py definitions FUNCTION_NAME --offset 0 --limit 20
  python /tool.py search 'CONCEPT_OR_FACT'
  python /tool.py inspect PREMISE_ID
  python /tool.py status plan.json --limit {page_limit}
  python /tool.py validate plan.json
  python /tool.py preflight plan.json
  python /tool.py submit plan.json

Rules:
- `status` and `validate` check local draft invariants (no unknown IDs, no duplicate assignments, no same-theory duplicate short lemma names, valid Theory names) and save a recovery checkpoint of your draft without requiring full coverage yet.
- Before finishing, ensure `unassigned_count == 0`, no empty Theories remain, `preflight` passes Isabelle declaration checking, and `submit plan.json` returns `"submitted": true`.
- Do not access external networks, `/codex-home`, or modify `/input` or `/tool.py`.
"""


class RPCServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def start_service(harness, api):
    api = Path(api)
    api.mkdir(parents=True, exist_ok=True)
    endpoint = api / 'planner.sock'
    if endpoint.exists():
        endpoint.unlink()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            line = self.rfile.readline(8_000_001)
            try:
                if len(line) > 8_000_000:
                    raise ValueError('request too large')
                result = harness.dispatch(json.loads(line))
            except Exception as exc:
                result = {'valid': False, 'error': 'Harness request failed: ' + type(exc).__name__}
            self.wfile.write(json.dumps(result, ensure_ascii=False).encode('utf-8') + b'\n')

    server = RPCServer(str(endpoint), Handler)
    endpoint.chmod(0o666)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def snapshot_file(path):
    """Never follow an agent-controlled symlink into the supervisor filesystem."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > 2_000_000:
                return None
            return stream.read(2_000_001).decode('utf-8')
    except (OSError, UnicodeError):
        return None


def restore_workspace_from_checkpoint(workspace: Path, base_snapshot: Path, harness: WorkspaceHarness):
    """Restore workspace cleanly on timeout: wipe to base_snapshot first, then overlay latest validated checkpoint."""
    if workspace.exists():
        shutil.rmtree(workspace)
    shutil.copytree(base_snapshot, workspace, symlinks=True)
    checkpoint = harness.latest_checkpoint()
    if checkpoint is not None:
        (workspace / 'plan.json').write_text(
            json.dumps(checkpoint['proposal'], ensure_ascii=False, indent=2) + '\n',
            encoding='utf-8',
        )
        if isinstance(checkpoint.get('notes_text'), str):
            (workspace / 'NOTES.md').write_text(checkpoint['notes_text'], encoding='utf-8')
    return checkpoint


def container_command(settings, policy, public, workspace, api, isolation, *, tool=None):
    tool = tool or Path(__file__).with_name('workspace_tools.py')
    from regen.infrastructure.provider_runtime import clean_runtime_arguments
    binary = Path(settings['codex_bin']).resolve()
    effort = policy['model'].get('reasoning_effort', 'medium')
    logical = [
        str(binary),
        '-m', policy['model']['model'], '-C', '/workspace', '-s', 'danger-full-access', '-a', 'never',
        'exec', '--skip-git-repo-check', *clean_runtime_arguments(settings, effort),
        '-c', 'web_search="disabled"',
        '--json', '-o', '/workspace/final.txt', '-',
    ]
    command = isolation.command(logical)
    old = f'type=bind,src={isolation.cwd},dst={isolation.cwd}'
    command[command.index(old)] = f'type=bind,src={isolation.cwd},dst=/workspace'
    command[command.index('--workdir') + 1] = '/workspace'
    index = command.index(isolation.image)
    command[index:index] = [
        '--mount', f'type=bind,src={Path(public).resolve()},dst=/input,readonly',
        '--mount', f'type=bind,src={Path(api).resolve()},dst=/api,readonly',
        '--mount', f'type=bind,src={tool.resolve()},dst=/tool.py,readonly',
    ]
    return command


def call_worker(settings, policy, output, public, workspace, api, text, number):
    prefix = output / f'transcript/workspace-agent-{number:06d}'
    prefix.parent.mkdir(parents=True, exist_ok=True)

    def artifact(suffix):
        return Path(str(prefix) + suffix)

    if artifact('.meta.json').exists():
        raise ValueError('Never overwrite a model call.')
    artifact('.prompt.txt').write_text(text, encoding='utf-8')
    (workspace / 'final.txt').unlink(missing_ok=True)
    started = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()
    meta = {
        'state': 'running',
        'provider': 'codex-workspace-audited',
        'scope': 'repository-planning-only',
        'model': policy['model']['model'],
        'reasoning_effort': policy['model'].get('reasoning_effort', 'medium'),
        'started_at': started,
        'prompt_sha256': hashlib.sha256(text.encode()).hexdigest(),
        'external_isolation': 'model-os-isolation-v1',
        'timed_out': False,
    }
    save(artifact('.meta.json'), meta)
    from regen.infrastructure.provider_runtime import (
        prepare_provider_home,
        provider_isolation_options,
        provider_requires_auth,
    )
    with clean_codex_home(
        prefix='regen-planner-private-',
        require_auth=provider_requires_auth(settings),
        forbidden_roots=(output, public, workspace, api),
    ) as auth_home:
        private = str(auth_home.base)
        home = auth_home.home
        prepare_provider_home(home, settings, reasoning_effort=policy['model'].get('reasoning_effort', 'medium'))
        config = settings['model_isolation']
        isolation = ModelIsolation(
            base=private,
            client=settings['codex_bin'],
            cwd=workspace,
            home=home,
            image=policy.get('worker_image', config['image']),
            proxy=config.get('transport_proxy'),
            **provider_isolation_options(settings),
        )
        process = None
        guard = None
        isolation_closed = False
        auth_home.require_stopped(lambda: isolation_closed and (process is None or process.poll() is not None))
        try:
            from regen.planning.planner_owner_guard import owner_identity
            with artifact('.owner.log').open('w') as guard_log:
                guard = subprocess.Popen(
                    [
                        sys.executable, '-m', 'regen.planning.planner_owner_guard',
                        '--private', private, '--owner', str(os.getpid()),
                        '--identity', owner_identity(os.getpid()),
                        '--container', isolation.name,
                    ],
                    cwd=Path(__file__).resolve().parents[2],
                    stdin=subprocess.DEVNULL,
                    stdout=guard_log,
                    stderr=guard_log,
                    start_new_session=True,
                )
            guard_deadline = time.monotonic() + 5
            while not (Path(private) / 'guardian.ready').exists():
                if guard.poll() is not None or time.monotonic() > guard_deadline:
                    raise RuntimeError('planner owner guardian failed to initialize')
                time.sleep(.02)
            command = container_command(settings, policy, public, workspace, api, isolation)
            meta.update(
                container=isolation.name,
                isolation={
                    **isolation.evidence(),
                    'filesystem': 'sanitized-input-readonly-tool-rpc-private-draft-clean-auth-home',
                    'resources': {'cpus': 2, 'memory_bytes': 2147483648, 'pids': 128},
                },
            )
            save(artifact('.meta.json'), meta)
            with artifact('.ndjson').open('w') as raw, artifact('.stderr.txt').open('w') as err:
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=raw, stderr=err, text=True)
                try:
                    process.communicate(text, timeout=policy['model'].get('timeout_seconds', 1800))
                    code = process.returncode
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    code = 124
                    meta['timed_out'] = True
        finally:
            try:
                isolation.close()
                isolation_closed = True
            finally:
                try:
                    if process is not None and process.poll() is None:
                        process.kill()
                        process.wait()
                finally:
                    if guard is not None:
                        guard.terminate()
                        guard.wait(timeout=5)
    final = snapshot_file(workspace / 'final.txt') or ''
    artifact('.final.txt').write_text(final, encoding='utf-8')
    events = []
    invalid_lines = 0
    for line in artifact('.ndjson').read_text(encoding='utf-8').splitlines():
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError('event must be an object')
            events.append(event)
        except ValueError:
            invalid_lines += 1
    types = sorted({e['item']['type'] for e in events if isinstance(e.get('item'), dict) and 'type' in e['item']})
    audit = {
        'allowed_item_types': sorted(ALLOWED_EVENTS),
        'observed_item_types': types,
        'forbidden_item_types': sorted(set(types) - ALLOWED_EVENTS),
        'invalid_json_lines': invalid_lines,
        'contract_visibility': policy.get('contract_visibility', 'owner-blind-v1'),
    }
    save(artifact('.audit.json'), audit)
    meta.update(
        state='complete' if code == 0 else 'failed',
        returncode=code,
        wall_ms=int((time.monotonic() - t0) * 1000),
        finished_at=datetime.now(timezone.utc).isoformat(),
        codex_sha256=settings['codex_sha256'],
    )
    for suffix, key in [('.ndjson', 'raw'), ('.stderr.txt', 'stderr'), ('.final.txt', 'final'), ('.audit.json', 'audit')]:
        meta[key + '_sha256'] = hashlib.sha256(artifact(suffix).read_bytes()).hexdigest()
    save(artifact('.meta.json'), meta)
    if audit['forbidden_item_types'] or (invalid_lines and not meta['timed_out']):
        raise ValueError('Workspace call failed tool audit.')
    return meta, prefix


def verify_worker_call(prefix, policy, codex_sha256):
    prefix = Path(prefix)

    def path(suffix):
        return Path(str(prefix) + suffix)

    meta = json.loads(path('.meta.json').read_text(encoding='utf-8'))
    expected = {
        'state': 'complete',
        'returncode': 0,
        'timed_out': False,
        'provider': 'codex-workspace-audited',
        'scope': 'repository-planning-only',
        'model': policy['model']['model'],
        'reasoning_effort': policy['model'].get('reasoning_effort', 'medium'),
        'codex_sha256': codex_sha256,
    }
    if any(meta.get(k) != v for k, v in expected.items()):
        raise ValueError('Submission lacks a completed matching workspace model call.')
    for key, suffix in [('prompt', '.prompt.txt'), ('raw', '.ndjson'), ('final', '.final.txt'),
                        ('stderr', '.stderr.txt'), ('audit', '.audit.json')]:
        if hashlib.sha256(path(suffix).read_bytes()).hexdigest() != meta.get(key + '_sha256'):
            raise ValueError('Workspace transcript integrity mismatch: ' + key)
    return meta


def run_agent(planning_input_path, policy, output, *, dataset_root=None):
    output = Path(output).resolve()
    if not policy.get('_allow_external_call'):
        raise ValueError('Workspace planning requires authorized external calls.')
    output.mkdir(parents=True, exist_ok=True)
    marker = output / 'planning-attempt.json'
    if any((output / name).exists() for name in ('workspace-binding.json', 'control', 'transcript')):
        raise ValueError('Repository planning is fresh-only; use a new output directory.')
    with marker.open('x') as stream:
        json.dump({'policy': 'fresh-only-v1', 'status': 'started'}, stream)

    settings = model_settings()
    if hashlib.sha256(Path(settings['codex_bin']).read_bytes()).hexdigest() != settings['codex_sha256']:
        raise ValueError('Pinned Codex executable changed.')
    write_immutable_json(output / 'workspace-binding.json', {
        'model': policy['model'],
        'codex_sha256': settings['codex_sha256'],
        'policy': {k: v for k, v in policy.items() if not k.startswith('_')},
    })
    harness = WorkspaceHarness(
        planning_input_path,
        output,
        native_checker(dataset_root or Path(planning_input_path).parent, policy.get('preflight_seconds', 900)),
        visibility=policy.get('contract_visibility', 'owner-blind-v1'),
    )
    public = output / 'public'
    public.mkdir(exist_ok=True)
    workspace = output / 'workspace'
    workspace.mkdir(exist_ok=True)

    contract_file_access = bool(policy.get('contract_file_access', False))
    catalog_file_access = bool(policy.get('catalog_file_access', False))
    page_limit = int(policy.get('page_limit', 24))
    if contract_file_access:
        save(public / 'contracts.json', harness.view.payload['contracts'])
    if catalog_file_access:
        save(public / 'catalog.json', {
            'summary': harness.catalog.summary_metadata(),
            'contracts': harness.catalog.cards,
        })
    save(public / 'README.json', harness.catalog.summary_metadata())

    base_prompt = instruction(
        harness.view.payload,
        contract_file_access=contract_file_access,
        catalog_file_access=catalog_file_access,
        page_limit=page_limit,
    )
    harness.view.assert_no_owner_disclosure(base_prompt)

    from regen.infrastructure.model_isolation import transport_root
    api = Path(tempfile.mkdtemp(prefix='rp-', dir=transport_root()))
    server, thread = start_service(harness, api)
    number = 0
    max_timeouts = int(policy.get('max_timeout_continuations', 3))
    timeouts = 0
    prompt_text = base_prompt
    try:
        while True:
            with tempfile.TemporaryDirectory(prefix='regen-planning-snap-') as tmp:
                base_snapshot = Path(tmp) / 'workspace'
                shutil.copytree(workspace, base_snapshot, symlinks=True)
                if number >= policy.get('max_calls', float('inf')):
                    raise RuntimeError('Planning call budget exhausted')
                number += 1
                harness.active_call = number
                meta, prefix = call_worker(
                    settings, policy, output, public, workspace, api, prompt_text, number
                )
                if meta['timed_out']:
                    timeouts += 1
                    with harness.lock:
                        # Unconfirmed submission from a timed-out call never becomes valid.
                        if harness.submitted and harness.submitted.get('call_number') == number:
                            harness.submitted = None
                            (output / 'control/submitted.json').unlink(missing_ok=True)
                        restored = restore_workspace_from_checkpoint(workspace, base_snapshot, harness)
                    if timeouts > max_timeouts:
                        raise TimeoutError('Initial planning exceeded timeout continuation limit')
                    prompt_text = (
                        base_prompt
                        + '\nPrevious call timed out. Your latest validated draft checkpoint '
                        + ('was restored in /workspace/plan.json.' if restored else 'was empty; start plan.json.')
                        + ' Check `status plan.json` and continue until `submit plan.json` succeeds.\n'
                    )
                    continue
                if meta['returncode'] != 0:
                    raise RuntimeError('Workspace model call failed; inspect ' + str(prefix) + '.stderr.txt')
                verify_worker_call(prefix, policy, settings['codex_sha256'])
                if harness.submitted is not None:
                    canonical, bundle = harness.artifacts()
                    save(marker, {'policy': 'fresh-only-v1', 'status': 'submitted'})
                    return {'status': 'submitted', 'proposal': canonical, 'artifacts': bundle, 'plan_prefix': prefix}
                prompt_text = (
                    base_prompt
                    + '\nContinue your existing draft in /workspace/plan.json and NOTES.md. '
                    'No explicit submit was recorded; check `status plan.json`, run `preflight`, and `submit`.\n'
                )
    except BaseException as error:
        abort = getattr(harness.native_check, 'abort', None)
        if abort is not None:
            abort()
        save(marker, {'policy': 'fresh-only-v1', 'status': 'failed', 'error_type': type(error).__name__})
        raise
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        endpoint = api / 'planner.sock'
        if endpoint.exists():
            endpoint.unlink()
        shutil.rmtree(api, ignore_errors=True)
