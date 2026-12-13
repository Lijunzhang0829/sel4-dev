"""One disposable container and RPC endpoint per physical Worker lease."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

from regen.construction.agent_harness import start_theory_service
from regen.management.budget import validate_usage
from regen.management.model_worker import ModelWorker


def isolated_command(image, api, notes, inputs, command, name):
    tool = Path(__file__).resolve().parents[1] / 'construction' / 'agent_tools.py'
    return ['docker', 'run', '--rm', '--name', name, '--network', 'none', '--read-only',
            '--user', f'{os.getuid()}:{os.getgid()}', '--cap-drop=ALL', '--security-opt=no-new-privileges',
            '--pids-limit', '128', '--memory', '2g', '--cpus', '2',
            '--workdir', '/workspace', '-v', f'{notes}:/workspace', '-v', f'{api}:/api:ro',
            '-v', f'{inputs}:/input:ro', '-v', f'{tool}:/tool.py:ro', image, *command]


def stop_group(proc):
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        except ProcessLookupError:
            proc.wait()


class ProviderRateLimitError(RuntimeError):
    """Provider rejected a turn due to HTTP 429 / rate limiting before producing billable output."""


class ProviderRequestError(RuntimeError):
    """Provider rejected a turn due to HTTP 400/401/403/404 before producing billable output."""


def _classify_provider_error(message: str) -> str | None:
    text = (message or '').lower()
    if not text:
        return None
    if any(tok in text for tok in ('429', 'too many requests', 'rate_limit', 'rate limit')):
        return 'rate_limit'
    if any(tok in text for tok in (
        '"status":400', '"status": 400', '"status":401', '"status": 401',
        '"status":403', '"status": 403', '"status":404', '"status": 404',
        'invalid_request_error', 'model_not_found', 'model_not_in_accessible_catalog',
        'authentication_error', 'permission_error', 'unauthorized',
    )):
        return 'provider_rejected'
    return None


class UsageStream:
    """Consume complete JSONL records, checkpointing each valid provider receipt."""

    def __init__(self, budget, dispatch):
        self.budget = budget
        self.dispatch = dispatch
        self.usage = {}
        self.open_turn = False
        self.uncertain = False
        self.turn_billable_activity = False
        self.last_provider_error = None
        self.terminal_retry_exhausted = False
        self.zero_cost_failure_kind = None
        self.zero_cost_failure_reason = None

    def drain(self, events, *, eof):
        while True:
            pos = events.tell()
            line = events.readline()
            if not line:
                break
            if not line.endswith(b'\n') and not eof:
                events.seek(pos)
                break
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                # Textual diagnostics can be interleaved with JSONL. A torn JSON
                # record may contain another billable turn, so keep its tail open.
                if line.lstrip().startswith(b'{'):
                    self.uncertain = True
                continue
            if not isinstance(event, dict):
                continue
            etype = event.get('type')
            if etype == 'turn.started':
                self.uncertain |= self.open_turn
                self.open_turn = True
                self.turn_billable_activity = False
                self.last_provider_error = None
                self.terminal_retry_exhausted = False
                self.zero_cost_failure_kind = None
                self.zero_cost_failure_reason = None
                continue
            if etype in ('item.started', 'item.updated', 'item.completed'):
                item = event.get('item')
                if isinstance(item, dict) and item.get('type') not in (None, 'error'):
                    self.turn_billable_activity = True
                    self.zero_cost_failure_kind = None
                    self.zero_cost_failure_reason = None
                continue
            if etype == 'error':
                msg = str(event.get('message') or '')
                if msg:
                    self.last_provider_error = msg
                    if 'exceeded retry limit' in msg.lower() and _classify_provider_error(msg) is not None:
                        self.terminal_retry_exhausted = True
                continue
            if etype == 'turn.failed':
                err = event.get('error')
                msg = str((err.get('message') if isinstance(err, dict) else err) or self.last_provider_error or 'turn.failed')
                self.last_provider_error = msg
                kind = _classify_provider_error(msg)
                if self.open_turn and not self.turn_billable_activity and kind is not None:
                    self.open_turn = False
                    self.zero_cost_failure_kind = kind
                    self.zero_cost_failure_reason = msg
                else:
                    self.uncertain = True
                continue
            if etype != 'turn.completed':
                continue
            try:
                receipt = validate_usage(event.get('usage'))
                if not {'input_tokens', 'output_tokens'}.intersection(event['usage']):
                    raise ValueError('Missing token counts')
            except ValueError:
                self.uncertain = True
                continue
            self.open_turn = False
            self.turn_billable_activity = False
            self.zero_cost_failure_kind = None
            self.zero_cost_failure_reason = None
            self.usage = {k: self.usage.get(k, 0) + n for k, n in receipt.items()}
            self.budget.heartbeat(self.dispatch, observed_usage=self.usage)

        if eof and self.open_turn and not self.turn_billable_activity and not self.uncertain and self.last_provider_error:
            kind = _classify_provider_error(self.last_provider_error)
            if kind is not None:
                self.open_turn = False
                self.zero_cost_failure_kind = kind
                self.zero_cost_failure_reason = self.last_provider_error


def run_worker(harness, budget, stop, command, image='python:3.11-slim', timeout=1800, *,
               close_grace=60, rate_limit_retryable=False):
    ws = harness.workspace
    dispatch = harness.session.worker_id
    name = 'regen-agent-' + dispatch
    inputs = ws.root / 'calls' / dispatch / 'input'
    inputs.mkdir(parents=True)
    notes = ws.root / 'notes'
    notes.mkdir(exist_ok=True)
    harness.budget_warnings = budget.warnings(ws.theory_id, 0)
    if harness.budget_warnings:
        (inputs.parent / 'budget-warnings.json').write_text(json.dumps(harness.budget_warnings))
    (inputs / 'summary.json').write_text(json.dumps(harness.handle({'action': 'summary'})['data']))
    budget.ensure_begun(dispatch, ws.theory_id)
    with tempfile.TemporaryDirectory(prefix='pm-rpc-') as folder, ExitStack() as stack:
        api = Path(folder)
        server, thread, _ = start_theory_service(harness, api)
        proc = None
        stream = UsageStream(budget, dispatch)
        try:
            if isinstance(command, ModelWorker):
                argv, source = stack.enter_context(command.launch(inputs, notes, api, dispatch))
                name = 'regen-model-' + dispatch
            else:
                argv = isolated_command(image, api, notes, inputs, command, name)
                source = subprocess.DEVNULL
            with (inputs.parent / 'events.jsonl').open('w') as out, (inputs.parent / 'stderr').open('w') as err:
                proc = subprocess.Popen(argv, stdin=source, stdout=out, stderr=err, start_new_session=True)
                budget.heartbeat(dispatch, proc.pid)
                deadline = time.monotonic() + timeout
                closing_at = None
                provider_abort_at = None
                limited = False
                with (inputs.parent / 'events.jsonl').open('rb') as events:
                    while True:
                        done = proc.poll() is not None
                        stream.drain(events, eof=done)
                        tokens = stream.usage.get('input_tokens', 0) + stream.usage.get('output_tokens', 0)
                        warnings = budget.warnings(ws.theory_id, tokens)
                        if warnings != harness.budget_warnings:
                            harness.budget_warnings = warnings
                            (inputs.parent / 'budget-warnings.json').write_text(json.dumps(warnings))
                        if done:
                            break
                        budget.heartbeat(dispatch)
                        now = time.monotonic()
                        if ws.meta['lease_epoch'] != harness.session.lease_epoch and closing_at is None:
                            closing_at = now + close_grace
                        if (provider_abort_at is None and not stream.turn_billable_activity
                                and (stream.zero_cost_failure_kind is not None or stream.terminal_retry_exhausted)):
                            provider_abort_at = now + 1.0
                        limited = (tokens >= budget.limits.get('dispatch_tokens', float('inf'))
                                   or budget.blocked(ws.theory_id) or budget.exhausted())
                        cutoff = min(t for t in (deadline, closing_at, provider_abort_at) if t is not None)
                        if stop.is_set() or limited or now >= cutoff:
                            stop_group(proc)
                        else:
                            time.sleep(.1)
            with ws._lock:
                targets = set(harness.spec_targets)
            waiting_checker = getattr(harness, 'waiting_checker_seconds', 0.0)
            if stream.zero_cost_failure_kind is not None and not stream.open_turn and not stream.uncertain:
                note_tag = (
                    'zero_output_provider_error:rate_limit_retry'
                    if (stream.zero_cost_failure_kind == 'rate_limit' and rate_limit_retryable and not stream.usage)
                    else f'zero_output_provider_error:{stream.zero_cost_failure_kind}'
                )
                budget.finish(dispatch, stream.usage, note_tag, targets=targets, waiting_checker=waiting_checker)
                if stream.zero_cost_failure_kind == 'rate_limit':
                    raise ProviderRateLimitError(stream.zero_cost_failure_reason)
                raise ProviderRequestError(stream.zero_cost_failure_reason)
            handed_off = ws.meta['lease_epoch'] != harness.session.lease_epoch
            if (not stream.usage or stream.open_turn or stream.uncertain
                    or (proc.returncode and (handed_off or not limited))):
                raise RuntimeError('Unconfirmed Worker usage: ' + dispatch)
            budget.finish(dispatch, stream.usage, targets=targets, waiting_checker=waiting_checker)
        finally:
            try:
                if proc:
                    stop_group(proc)
                    subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=20)
                else:
                    budget.finish(dispatch, {}, 'Worker did not start')
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
