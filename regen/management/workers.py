"""One disposable container and RPC endpoint per physical Worker lease."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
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
    """Provider explicitly failed a turn due to HTTP 429 / rate limit before billable turn output."""


class ProviderRequestError(RuntimeError):
    """Provider explicitly failed a turn due to HTTP 400/401/403/404/quota rejection before billable turn output."""


_RATE_LIMIT_CODES = frozenset({
    'rate_limit_exceeded',
    'rate_limit_error',
    'too_many_requests',
})

_REJECTED_CODES = frozenset({
    'invalid_request_error',
    'model_not_found',
    'model_not_in_accessible_catalog',
    'authentication_error',
    'permission_error',
    'invalid_api_key',
    'unauthorized',
    'insufficient_quota',
    'billing_hard_limit_reached',
})

_HTTP_429_RE = re.compile(
    r'\b(?:http(?:/\d(?:\.\d)?)?\s+|(?:http_|last\s+)?status(?:\s+code)?\s*[:=]\s*)429\b'
    r'|\b429\s+too\s+many\s+requests\b',
    re.IGNORECASE,
)

_HTTP_4XX_REJECT_RE = re.compile(
    r'\b(?:http(?:/\d(?:\.\d)?)?\s+|(?:http_|last\s+)?status(?:\s+code)?\s*[:=]\s*)(?:400|401|403|404|422)\b',
    re.IGNORECASE,
)

_IN_PROGRESS_RETRY_RE = re.compile(
    r'^\s*reconnecting\b|\breconnecting\.\.\.|\bretrying\s+in\b',
    re.IGNORECASE,
)


def _extract_json_dicts(raw) -> list[dict]:
    found = []
    queue = [raw]
    seen_texts = set()
    while queue:
        item = queue.pop(0)
        if isinstance(item, dict):
            found.append(item)
            for key in ('error', 'data', 'details', 'cause', 'message'):
                val = item.get(key)
                if isinstance(val, (dict, str)):
                    queue.append(val)
        elif isinstance(item, str):
            s = item.strip()
            if not s or s in seen_texts:
                continue
            seen_texts.add(s)
            if s.startswith('{') and s.endswith('}'):
                try:
                    parsed = json.loads(s)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    queue.append(parsed)
                    continue
            start = s.find('{')
            end = s.rfind('}')
            if 0 <= start < end:
                snippet = s[start:end + 1]
                if snippet not in seen_texts:
                    try:
                        parsed = json.loads(snippet)
                    except ValueError:
                        parsed = None
                    if isinstance(parsed, dict):
                        queue.append(parsed)
    return found


def _classify_provider_error(raw_error) -> str | None:
    """Classify ONLY explicit terminal provider rejections; never match bare numbers or reconnect logs."""
    if raw_error is None:
        return None
    text = (
        str(raw_error.get('message') or json.dumps(raw_error, ensure_ascii=False))
        if isinstance(raw_error, dict)
        else str(raw_error)
    ).strip()
    if not text or _IN_PROGRESS_RETRY_RE.search(text):
        return None

    # 1. Structured HTTP status and provider error codes take priority.
    structs = _extract_json_dicts(raw_error)
    codes = set()
    statuses = []
    for obj in structs:
        for skey in ('status', 'http_status', 'status_code'):
            val = obj.get(skey)
            if type(val) is int:
                statuses.append(val)
        for ckey in ('code', 'type', 'subreason', 'error_code'):
            val = obj.get(ckey)
            if isinstance(val, str) and val.strip():
                codes.add(val.strip().lower())

    if codes & _REJECTED_CODES:
        return 'provider_rejected'
    if codes & _RATE_LIMIT_CODES:
        return 'rate_limit'
    for st in statuses:
        if st == 429:
            return 'rate_limit'
        if st in (400, 401, 403, 404, 422):
            return 'provider_rejected'

    # 2. Fallback ONLY for explicit terminal HTTP status phrases (never bare '429' substrings).
    if _HTTP_429_RE.search(text):
        return 'rate_limit'
    if _HTTP_4XX_REJECT_RE.search(text):
        return 'provider_rejected'
    return None


class WorkerStalled(RuntimeError):
    """Raised after local process shutdown, before any usage settlement."""


class ImportHandoffInterrupted(RuntimeError):
    """The model lost its final usage receipt after transferring its lease."""


class ProgressWatch:
    def __init__(self, now):
        self.last = now
        self.stage = 0
        self.progress = 0

    def poll(self, now, progress, busy):
        if busy or progress != self.progress:
            self.last, self.progress, self.stage = now, progress, 0
        idle = now - self.last
        stage = 3 if idle >= 900 else 2 if idle >= 600 else 1 if idle >= 300 else 0
        if stage > self.stage:
            self.stage = stage
            return ('', 'suspected_stall', 'idle_diagnosis', 'stalled')[stage]


class UsageStream:
    """Shared JSONL usage state machine for Construction workers and Planning transcripts."""

    def __init__(self, budget=None, dispatch=None, *, strict_json=False, work_progress=None):
        self.budget = budget
        self.dispatch = dispatch
        self.strict_json = strict_json
        self.usage = {}
        self._work_progress = work_progress
        self.activity = self.errors = 0
        self.failed_commands = self.repeated_failures = 0
        self._last_failure = None
        self.reconnects = self.recovered_streams = 0
        self.transport_failure = False
        self.completed_turns = 0
        self.invalid_json_lines = 0
        self.open_turn = False
        self.uncertain = False
        self.turn_billable_activity = False
        self.zero_cost_failure_kind = None
        self.zero_cost_failure_reason = None

    @property
    def progress(self):
        # Only host-side evidence can attest to work on the leased Theory.
        return self._work_progress() if self._work_progress else 0

    def _activity(self):
        if self.transport_failure:
            self.recovered_streams += 1
        self.transport_failure = False
        self.activity += 1

    def drain(self, events, *, eof):
        while True:
            pos = events.tell()
            line = events.readline()
            if not line:
                break
            if not line.endswith(b'\n') and not eof:
                events.seek(pos)
                break
            stripped = line.strip()
            if not stripped:
                continue
            try:
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError('JSONL record must be an object')
            except (ValueError, UnicodeError, RecursionError):
                self.invalid_json_lines += 1
                # In worker stdout, non-JSON diagnostic lines may be interleaved,
                # whereas a torn '{...' JSON line or any invalid line in strict_json
                # mode leaves turn accounting unconfirmed.
                if self.strict_json or stripped.startswith(b'{'):
                    self.uncertain = True
                    self.zero_cost_failure_kind = None
                    self.zero_cost_failure_reason = None
                continue
            etype = event.get('type')
            if etype == 'error':
                self.errors += 1
                if _IN_PROGRESS_RETRY_RE.search(str(event.get('message', ''))):
                    self.transport_failure = True
                    self.reconnects += 1
            elif etype == 'turn.completed':
                self._activity()
            if etype == 'turn.started':
                self.uncertain |= self.open_turn
                self.open_turn = True
                self.turn_billable_activity = False
                self.zero_cost_failure_kind = None
                self.zero_cost_failure_reason = None
                continue
            if etype in ('item.started', 'item.updated', 'item.completed'):
                item = event.get('item')
                if isinstance(item, dict) and item.get('type') not in (None, 'error'):
                    self._activity()
                    if etype == 'item.completed' and item.get('type') == 'command_execution':
                        code = item.get('exit_code')
                        if code not in (None, 0) or item.get('status') == 'failed':
                            self.failed_commands += 1
                            output = str(item.get('aggregated_output') or '')[-2048:].strip()
                            signature = (code, hashlib.sha256(output.encode('utf8', 'replace')).digest())
                            self.repeated_failures += int(signature == self._last_failure)
                            self._last_failure = signature
                    self.turn_billable_activity = True
                    self.zero_cost_failure_kind = None
                    self.zero_cost_failure_reason = None
                continue
            if etype == 'error':
                # Intermediate error/reconnect diagnostics are NOT terminal turn outcomes.
                # Without a subsequent turn.completed or explicit turn.failed, open_turn
                # remains True so EOF fails closed with unconfirmed usage.
                continue
            if etype == 'turn.failed':
                err = event.get('error')
                msg = (
                    str(err.get('message') or json.dumps(err, ensure_ascii=False))
                    if isinstance(err, dict)
                    else str(err or 'turn.failed')
                )
                kind = _classify_provider_error(err if err is not None else msg)
                self.transport_failure = kind is None and bool(re.search(
                    r'connection (?:failed|reset|refused|timed out)|error sending request|'
                    r'(?:network|stream) disconnected|network (?:is )?unreachable|'
                    r'tls handshake|timed out connecting', msg, re.I))
                if self.open_turn and not self.turn_billable_activity and not self.uncertain and kind is not None:
                    self.open_turn = False
                    self.zero_cost_failure_kind = kind
                    self.zero_cost_failure_reason = msg
                else:
                    self.uncertain = True
                    self.zero_cost_failure_kind = None
                    self.zero_cost_failure_reason = None
                continue
            if etype != 'turn.completed':
                continue
            try:
                raw_usage = event.get('usage')
                receipt = validate_usage(raw_usage)
                if not {'input_tokens', 'output_tokens'}.intersection(raw_usage):
                    raise ValueError('Missing token counts')
            except ValueError:
                self.uncertain = True
                self.zero_cost_failure_kind = None
                self.zero_cost_failure_reason = None
                continue
            self.open_turn = False
            self.turn_billable_activity = False
            self.zero_cost_failure_kind = None
            self.zero_cost_failure_reason = None
            self.completed_turns += 1
            self.usage = {k: self.usage.get(k, 0) + n for k, n in receipt.items()}
            if self.budget is not None and self.dispatch is not None:
                self.budget.heartbeat(self.dispatch, observed_usage=self.usage,
                                      turn=(self.completed_turns, raw_usage))


def run_worker(harness, budget, stop, command, image='python:3.11-slim', timeout=1800, *,
               close_grace=60, rate_limit_decision=None):
    ws = harness.workspace
    dispatch = harness.session.worker_id
    name = 'regen-agent-' + dispatch
    proc = None
    server = None
    thread = None
    try:
        budget.ensure_begun(dispatch, ws.theory_id)
        inputs = ws.root / 'calls' / dispatch / 'input'
        inputs.mkdir(parents=True)
        notes = ws.root / 'notes'
        notes.mkdir(exist_ok=True)
        harness.budget_warnings = budget.warnings(ws.theory_id, 0)
        if harness.budget_warnings:
            (inputs.parent / 'budget-warnings.json').write_text(json.dumps(harness.budget_warnings))
        (inputs / 'summary.json').write_text(json.dumps(harness.handle({'action': 'summary'})['data']))
        with tempfile.TemporaryDirectory(prefix='pm-rpc-') as folder, ExitStack() as stack:
            api = Path(folder)
            server, thread, _ = start_theory_service(harness, api)
            stream = UsageStream(budget, dispatch, work_progress=harness.work_progress)
            if isinstance(command, ModelWorker):
                argv, source = stack.enter_context(command.launch(inputs, notes, api, dispatch))
                name = 'regen-model-' + dispatch
            else:
                argv = isolated_command(image, api, notes, inputs, command, name)
                source = subprocess.DEVNULL
            with (inputs.parent / 'events.jsonl').open('w') as out, (inputs.parent / 'stderr').open('w') as err:
                budget.mark_launching(dispatch)
                try:
                    proc = subprocess.Popen(argv, stdin=source, stdout=out, stderr=err, start_new_session=True)
                except (OSError, ValueError):
                    budget.abort_unstarted(dispatch, spawn_failed=True)
                    raise
                budget.heartbeat(dispatch, proc.pid)
                watch = ProgressWatch(time.monotonic())
                deadline = watch.last + timeout
                stalled = False
                closing_at = None
                provider_abort_at = None
                limited = False
                with (inputs.parent / 'events.jsonl').open('rb') as events:
                    while True:
                        done = proc.poll() is not None
                        before = stream.reconnects, stream.recovered_streams
                        stream.drain(events, eof=done)
                        if before != (stream.reconnects, stream.recovered_streams):
                            harness.management.telemetry.emit(
                                'worker_transport', ws.theory_id, dispatch,
                                reconnects=stream.reconnects, recovered_streams=stream.recovered_streams,
                                awaiting_progress=stream.transport_failure, completed_turns=stream.completed_turns)
                        tokens = stream.usage.get('input_tokens', 0) + stream.usage.get('output_tokens', 0)
                        warnings = budget.warnings(ws.theory_id, tokens)
                        if warnings != harness.budget_warnings:
                            harness.budget_warnings = warnings
                            (inputs.parent / 'budget-warnings.json').write_text(json.dumps(warnings))
                        if done:
                            break
                        budget.heartbeat(dispatch)
                        now = time.monotonic()
                        if (ws.meta['lease_epoch'] != harness.session.lease_epoch
                                or ws.meta['schedule_state'] == 'draining'
                                or getattr(harness.management, 'pausing', False)) and closing_at is None:
                            closing_at = now + close_grace
                        if (stream.zero_cost_failure_kind is not None
                                and not stream.open_turn
                                and not stream.turn_billable_activity
                                and not stream.uncertain):
                            if provider_abort_at is None:
                                provider_abort_at = now + 1.0
                        else:
                            provider_abort_at = None
                        limited = (tokens >= budget.limits.get('dispatch_tokens', float('inf'))
                                   or budget.blocked(ws.theory_id) or budget.exhausted())
                        phase_deadline = closing_at if closing_at is not None else deadline
                        cutoff = (
                            min(phase_deadline, provider_abort_at)
                            if provider_abort_at is not None
                            else phase_deadline
                        )
                        if (not stalled and isinstance(command, ModelWorker)
                                and closing_at is None and not limited and not stop.is_set()
                                and now < cutoff):
                            event = watch.poll(now, stream.progress, harness.worker_busy())
                            if event:
                                harness.management.journal.add(
                                    'worker_' + event, theory=ws.theory_id, operation=dispatch,
                                    idle_seconds=int(now-watch.last), errors=stream.errors,
                                    model_activity=stream.activity, work_progress=watch.progress,
                                    failed_commands=stream.failed_commands,
                                    repeated_failures=stream.repeated_failures,
                                    reconnects=stream.reconnects, recovered_streams=stream.recovered_streams,
                                    awaiting_transport_progress=stream.transport_failure,
                                    completed_turns=stream.completed_turns)
                                stalled = event == 'stalled'
                        if stalled or stop.is_set() or limited or now >= cutoff:
                            stop_group(proc)
                        else:
                            time.sleep(.1)
            # A socket request can still be committing the transfer when the
            # client dies before reading its reply. Drain it before inspecting ownership.
            server.shutdown()
            server.server_close()
            server = None
            with ws._lock:
                targets = set(harness.spec_targets)
            waiting_checker = harness.snapshot_waiting_checker_seconds()
            handed_off = ws.meta['lease_epoch'] != harness.session.lease_epoch
            if handed_off and isinstance(command, ModelWorker):
                from regen.management.import_jobs import owns_handoff
                if owns_handoff(ws, dispatch):
                    # A durable transfer survives a silent process exit. Only a
                    # complete final receipt can settle the old dispatch normally.
                    if (not stream.usage or stream.open_turn or stream.uncertain
                            or stream.turn_billable_activity):
                        raise ImportHandoffInterrupted(dispatch)
                    budget.finish(dispatch, stream.usage, 'confirmed after import handoff',
                                  targets=targets, waiting_checker=waiting_checker)
                    return
            if stalled or (isinstance(command, ModelWorker) and stream.transport_failure
                           and proc.returncode and not stop.is_set() and closing_at is None
                           and not limited):
                if not stalled:
                    harness.management.journal.add(
                        'worker_transport_exit', theory=ws.theory_id, operation=dispatch,
                        returncode=proc.returncode, reconnects=stream.reconnects,
                        completed_turns=stream.completed_turns)
                if stream.usage and not stream.open_turn and not stream.uncertain:
                    budget.finish(dispatch, stream.usage, 'stalled after confirmed turns',
                                  targets=targets, waiting_checker=waiting_checker)
                raise WorkerStalled(dispatch)
            if stream.zero_cost_failure_kind is not None and not stream.open_turn and not stream.uncertain:
                decision = None
                if stream.zero_cost_failure_kind == 'rate_limit' and rate_limit_decision:
                    decision = rate_limit_decision(stream.zero_cost_failure_reason)
                if not stream.usage:
                    note_tag = (
                        'zero_output_provider_error:rate_limit_retry'
                        if decision and decision['kind'] == 'worker_rate_limited'
                        else f'zero_output_provider_error:{stream.zero_cost_failure_kind}'
                    )
                else:
                    note_tag = f'provider_error_after_confirmed_turns:{stream.zero_cost_failure_kind}'
                budget.finish(dispatch, stream.usage, note_tag, targets=targets,
                              waiting_checker=waiting_checker, rate_limit=decision)
                if stream.zero_cost_failure_kind == 'rate_limit':
                    error = ProviderRateLimitError(stream.zero_cost_failure_reason)
                    error.decision = decision
                    raise error
                raise ProviderRequestError(stream.zero_cost_failure_reason)
            if (not stream.usage or stream.open_turn or stream.uncertain
                    or (proc.returncode and (handed_off or not limited))):
                raise RuntimeError('Unconfirmed Worker usage: ' + dispatch)
            budget.finish(dispatch, stream.usage, targets=targets, waiting_checker=waiting_checker)
    finally:
        try:
            if proc is not None:
                stop_group(proc)
                subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=20)
            else:
                budget.abort_unstarted(dispatch, 'Worker did not start')
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
            if thread is not None:
                thread.join()
