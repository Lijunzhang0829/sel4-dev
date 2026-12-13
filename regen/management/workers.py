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


class UsageStream:
    """Consume complete JSONL records, checkpointing each valid provider receipt."""

    def __init__(self, budget, dispatch):
        self.budget = budget
        self.dispatch = dispatch
        self.usage = {}
        self.open_turn = False
        self.uncertain = False

    def drain(self, events, *, eof):
        while True:
            pos = events.tell()
            line = events.readline()
            if not line:
                return
            if not line.endswith(b'\n') and not eof:
                events.seek(pos)
                return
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
            if event.get('type') == 'turn.started':
                self.uncertain |= self.open_turn
                self.open_turn = True
            if event.get('type') != 'turn.completed':
                continue
            try:
                receipt = validate_usage(event.get('usage'))
                if not {'input_tokens', 'output_tokens'}.intersection(event['usage']):
                    raise ValueError('Missing token counts')
            except ValueError:
                self.uncertain = True
                continue
            self.open_turn = False
            self.usage = {k: self.usage.get(k, 0) + n for k, n in receipt.items()}
            self.budget.heartbeat(self.dispatch, observed_usage=self.usage)


def run_worker(harness, budget, stop, command, image='python:3.11-slim', timeout=1800, *, close_grace=60):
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
    budget.begin(dispatch, ws.theory_id)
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
                        limited = (tokens >= budget.limits.get('dispatch_tokens', float('inf'))
                                   or budget.blocked(ws.theory_id) or budget.exhausted())
                        if stop.is_set() or limited or now >= (closing_at or deadline):
                            stop_group(proc)
                        else:
                            time.sleep(.1)
            handed_off = ws.meta['lease_epoch'] != harness.session.lease_epoch
            if (not stream.usage or stream.open_turn or stream.uncertain
                    or (proc.returncode and (handed_off or not limited))):
                raise RuntimeError('Unconfirmed Worker usage: ' + dispatch)
            with ws._lock:
                targets = set(harness.spec_targets)
            budget.finish(dispatch, stream.usage, targets=targets)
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
