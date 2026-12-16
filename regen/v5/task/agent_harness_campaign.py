"""Run a timed Codex campaign around its own Refine harness in the isolated container."""

import datetime
import hashlib
import tempfile
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time

from vero.isabelle.response_usage import ResponseUsageCollector
from vero.isabelle.telemetry import EventLog


LOG = Path('/log')
STATE = Path('/work/state/refine')
TASK = Path('/task')
MODEL = 'gpt-6.3-astra'
EFFORT = 'medium'
RUN = os.environ['CAMPAIGN_ID']
BUDGET = int(os.environ['CAMPAIGN_SECONDS'])


def write_json(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.chmod(0o644)
    temporary.replace(path)


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def selected_contracts():
    path = STATE / 'selected.json'
    if not path.is_file():
        return set()
    return set(json.loads(path.read_bytes()))


def stop_agent_processes():
    agent_uid = os.environ['HARNESS_UID']
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for folder in Path('/proc').glob('[0-9]*'):
            try:
                uid = next(line.split()[1] for line in (folder / 'status').read_text().splitlines()
                           if line.startswith('Uid:'))
                if uid == agent_uid:
                    os.kill(int(folder.name), sig)
            except (ProcessLookupError, FileNotFoundError):
                continue
        if sig == signal.SIGTERM:
            time.sleep(2)


def verified_snapshot(expected):
    link = STATE / "built"
    selection = STATE / "selected.json"
    if not link.is_symlink() or selection.is_symlink() or not selection.is_file():
        return None
    repo = link.resolve()
    if repo.parent.parent != STATE / "runs" or repo.name != "repo":
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", repo.parent.name):
        return None
    selected = json.loads(selection.read_bytes())
    if not selected or not set(selected) <= expected:
        return None
    manifest = repo.parent / "manifest.json"
    result = repo.parent / "result.json"
    if any(p.is_symlink() or not p.is_file() for p in (manifest, result)):
        return None
    m = json.loads(manifest.read_bytes())
    r = json.loads(result.read_bytes())
    names = {"ROOT", *(f"Goal_{k}.thy" for k in selected)}
    if (m["inputs"] != selected or set(m["files"]) != names or
            {p.name for p in repo.iterdir()} != names or r["run"] != repo.parent.name
            or r["status"] != "passed" or r["operation"] != "build" or r["returncode"] != 0
            or r["benchmark_id"] != json.loads((TASK / "benchmark.json").read_bytes())["benchmark_id"]):
        return None
    for name in names:
        path = repo / name
        if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != m["files"][name]:
            return None
    return repo, names


def freeze_snapshot(expected):
    with tempfile.TemporaryDirectory(dir=LOG) as tmp:
        stage = Path(tmp) / "capture"
        stage.mkdir()
        selection = STATE / "selected.json"
        if selection.is_file() and not selection.is_symlink():
            shutil.copyfile(selection, stage / "selected.json")
        try:
            verified = verified_snapshot(expected)
        except (OSError, ValueError, TypeError, KeyError):
            verified = None
        if verified:
            repo, names = verified
            (stage / "repo").mkdir()
            for name in names:
                shutil.copyfile(repo / name, stage / "repo" / name)
            for name in ("manifest.json", "result.json"):
                shutil.copyfile(repo.parent / name, stage / name)
        stage.rename(LOG / "cutoff")
    return bool(verified)


def cli_args(thread):
    args = ['runuser', '-u', 'harnessagent', '--', '/runtime/codex', 'exec', '--json',
            '--skip-git-repo-check', '--cd', '/work', '--dangerously-bypass-approvals-and-sandbox',
            '--model', MODEL, '-c', f'model_reasoning_effort="{EFFORT}"',
            '-c', 'features.multi_agent=true', '-c', 'features.multi_agent_v2=false',
            '-c', 'agents.max_threads=2', '-c', 'agents.max_depth=1',
            '-c', f'agents.default_subagent_model="{MODEL}"',
            '-c', f'agents.default_subagent_reasoning_effort="{EFFORT}"', '-c', 'web_search="disabled"']
    if thread:
        args.extend(['resume', thread])
    return args + ['-']


def root_thread(events):
    with events.open() as stream:
        for line in stream:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get('type') == 'thread.started':
                return entry['thread_id']
    return None


def main():
    if not Path('/.dockerenv').exists() or os.getuid() != 0 or int(os.environ['HARNESS_UID']) <= 0:
        raise RuntimeError('Dedicated campaign container required')
    benchmark = json.loads((TASK / 'benchmark.json').read_bytes())
    expected = {entry['id'] for entry in benchmark['contracts']}
    started = utc_now()
    until = time.monotonic() + BUDGET
    deadline = started + datetime.timedelta(seconds=BUDGET)
    common = {'run_id': RUN, 'started_at': started.isoformat(), 'deadline_at': deadline.isoformat(),
              'budget_seconds': BUDGET, 'targets': len(expected), 'model': MODEL, 'reasoning_effort': EFFORT,
              'agent_threads': 3, 'native_slots': 4}
    write_json(LOG / 'start.json', common)
    log = EventLog(LOG / 'metrics', {'schema_version': 1, 'run_id': RUN})
    received = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda signum, frame: received.append(signum))
    thread = None
    number = 0
    failures = 0
    reason = 'supervisor_error'
    env = {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}
    try:
        while time.monotonic() < until and not received:
            number += 1
            identity = f'{RUN}:{number:04d}'
            events = LOG / f'events-{number:04d}.jsonl'
            log.emit('invocation_started', event_id=f'start:{identity}', invocation_id=identity,
                     requested_model=MODEL, reasoning_effort=EFFORT, role='repository_agent',
                     accounting_exclusive_home=True)
            collector = ResponseUsageCollector(log, codex_home=Path(env['CODEX_HOME']), cli_events=events,
                                               invocation_id=identity, model=MODEL, reasoning_effort=EFFORT,
                                               exclusive_home=True)
            prompt = TASK / ('CONTINUE.txt' if thread else 'PROMPT.md')
            with prompt.open('rb') as stdin, events.open('wb') as stdout, \
                    (LOG / f'stderr-{number:04d}.log').open('wb') as stderr:
                process = subprocess.Popen(cli_args(thread), stdin=stdin, stdout=stdout, stderr=stderr,
                                           cwd='/work', env=env, start_new_session=True)
                while process.poll() is None and time.monotonic() < until and not received:
                    collector.poll()
                    if any(shutil.disk_usage(path).free < 15 * 2**30 or os.statvfs(path).f_favail < 10000
                           for path in ('/work', '/log')):
                        reason = 'storage_pressure'
                        break
                    write_json(LOG / 'status.json', {**common, 'status': 'running', 'invocation': number,
                               'selected_targets': len(expected & selected_contracts()),
                               'remaining_seconds': max(0, int(until - time.monotonic())),
                               'observed_at': utc_now().isoformat(), 'usage': collector.summary()})
                    time.sleep(min(5, max(0, until - time.monotonic())))
                if process.poll() is None:
                    stop_agent_processes()
                code = process.wait(timeout=15)
            summary = collector.finish('completed' if code == 0 else 'interrupted')
            log.emit('invocation_finished', event_id=f'end:{identity}', invocation_id=identity, returncode=code)
            write_json(LOG / f'usage-{number:04d}.json', summary)
            stop_agent_processes()
            if reason == 'storage_pressure':
                break
            if received or time.monotonic() >= until:
                reason = 'interrupted' if received else 'budget_exhausted'
                break
            if code:
                failures += 1
                thread = thread or root_thread(events)
                if not thread or failures > 3:
                    reason = 'agent_error'
                    break
                time.sleep(min(2**failures, max(0, until-time.monotonic())))
                continue
            if expected <= selected_contracts() and (STATE / 'built').is_symlink():
                reason = 'full_submission_ready_for_audit'
                break
            thread = thread or root_thread(events)
            if not thread:
                reason = 'missing_session_identity'
                break
        else:
            reason = 'interrupted' if received else 'budget_exhausted'
    finally:
        stop_agent_processes()
        built = freeze_snapshot(expected)
        if not built and reason == 'full_submission_ready_for_audit':
            reason = 'snapshot_invalid'
        final = {**common, 'status': reason, 'invocations': number, 'finished_at': utc_now().isoformat(),
                 'selected_targets': len(expected & selected_contracts()), 'frozen_built_snapshot': built,
                 'independent_audit': 'pending', 'remaining_seconds': max(0, int(until - time.monotonic()))}
        write_json(LOG / 'result.json', final)
        write_json(LOG / 'status.json', final)


if __name__ == '__main__':
    main()
