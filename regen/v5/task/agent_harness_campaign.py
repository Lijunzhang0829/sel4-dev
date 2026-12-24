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
from vero.isabelle import campaign_log as audit
from vero.isabelle.watchdog import Watchdog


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


def no_running_checks():
    for path in (STATE/"jobs").glob("*.json"):
        if json.loads(path.read_bytes())["state"] == "running":
            return False
    return not any((STATE/"services").glob("*/pending"))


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


def verified_snapshot(expected, *, exact=False):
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
    inputs = m["inputs"]
    if not inputs or not isinstance(inputs, dict) or (exact and inputs != selected):
        return None
    for k, item in inputs.items():
        if (k not in selected or selected[k] != item or not isinstance(item, dict)
                or any(dep not in inputs for dep in item["imports"])):
            return None
    names = {"ROOT", *(f"Goal_{k}.thy" for k in inputs)}
    for item in inputs.values():
        for lib in item.get("libraries", []):
            if not set(lib["imports"]) <= set(item["imports"]):
                return None
            names.add("Library_"+audit.hashed(lib)+".thy")
    if (set(m["files"]) != names or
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
            inputs = json.loads((repo.parent / "manifest.json").read_bytes())["inputs"]
            write_json(stage / "built-selection.json", inputs)
            (stage / "repo").mkdir()
            for name in names:
                shutil.copyfile(repo / name, stage / "repo" / name)
            for name in ("manifest.json", "result.json"):
                shutil.copyfile(repo.parent / name, stage / name)
        stage.rename(LOG / "cutoff")
    return bool(verified)


def cli_args(thread, agents):
    args = ['runuser', '-u', 'harnessagent', '--', '/runtime/codex', 'exec', '--json',
            '--skip-git-repo-check', '--cd', '/work', '--dangerously-bypass-approvals-and-sandbox',
            '--model', MODEL, '-c', f'model_reasoning_effort="{EFFORT}"',
            '-c', f'features.multi_agent={str(agents > 1).lower()}', '-c', 'features.multi_agent_v2=false',
            '-c', 'agents.max_depth=1',
            '-c', f'agents.default_subagent_model="{MODEL}"',
            '-c', f'agents.default_subagent_reasoning_effort="{EFFORT}"', '-c', 'web_search="disabled"']
    if agents > 1:
        args.extend(['-c', f'agents.max_threads={agents - 1}'])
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
    slots = int(os.environ.get("PM_NATIVE_SLOTS", "4"))
    agents = int(os.environ.get("PM_MAX_AGENTS", "3"))
    if agents <= 0:
        raise ValueError("Expected positive agent limit")
    if slots <= 0:
        raise ValueError("Expected positive native slot count")
    config = dict(budget_seconds=BUDGET, model=MODEL, reasoning_effort=EFFORT,
                  agent_threads=agents, native_slots=slots, threads=2, parallel_proofs=0)
    config["checker_policy"] = os.environ.get("PM_CHECKER_POLICY", "choice")
    if config["checker_policy"] not in ("choice","fixed-cold"):
        raise ValueError("Unknown checker policy")
    checkpoint = LOG / "resume.json"
    previous = json.loads(checkpoint.read_bytes()) if checkpoint.exists() else None
    config["heap_policy"] = audit.heap_policy(previous)
    initial = audit.environment(LOG, config)
    write_json(LOG / "environment-manifest.json", initial)
    reference = Path("/reference/environment-manifest.json")
    if os.environ.get("PM_REQUIRE_PAIR")=="1" or reference.exists():
        differences = audit.pair_differences(json.loads(reference.read_bytes()),initial)
        write_json(LOG/"pair-check.json", dict(differences=differences))
        if differences:
            raise ValueError("Incompatible reference environment: "+str(differences))
    consumed, number, thread = 0, 0, None
    log = EventLog(LOG / 'metrics', {'schema_version': 1, 'run_id': RUN})
    if previous:
        consumed = previous["consumed_seconds"]
        number = previous["invocations"]
        thread = root_thread(LOG / "events-0001.jsonl")
        if (previous.get("agent_threads", 3) != agents or
                previous.get("native_slots", 4) != slots or
                previous.get("budget_seconds", BUDGET) != BUDGET or
                previous.get("checker_policy", config["checker_policy"]) != config["checker_policy"] or
                previous.get("arm") and previous["arm"] != os.getenv("PM_ARM") or
                previous["run_id"] != RUN or not 0 < consumed < BUDGET or
                not thread or thread != previous["thread_id"] or number < 1 or
                not log.get(f"end:{RUN}:{number:04d}") or
                log.get(f"start:{RUN}:{number+1:04d}") or
                (LOG / f"events-{number+1:04d}.jsonl").exists() or
                audit.sha(STATE/"selected.json") != previous["selected_sha256"] or
                audit.sha(STATE/"board.json") != previous["board_sha256"] or
                audit.sha(TASK/"benchmark.json") != previous["benchmark_sha256"] or
                not any(Path(os.environ["CODEX_HOME"]).glob(f"sessions/**/*{thread}.jsonl"))):
            raise ValueError("Inconsistent campaign checkpoint")
        log.emit("campaign_resumed", previous_invocations=number, consumed_seconds=consumed,
                 thread_id=thread, selected_targets=len(selected_contracts()))
    started = utc_now()
    until = time.monotonic() + (BUDGET - consumed)
    deadline = started + datetime.timedelta(seconds=BUDGET - consumed)
    common = {'run_id': RUN, 'started_at': started.isoformat(), 'deadline_at': deadline.isoformat(),
              'budget_seconds': BUDGET, 'targets': len(expected), 'model': MODEL, 'reasoning_effort': EFFORT,
              'agent_threads': agents, 'native_slots': slots, 'heap_policy': config['heap_policy']}
    if previous:
        common.update(consumed_seconds=consumed, segment_budget_seconds=BUDGET-consumed,
                      original_started_at=previous["original_started_at"])
    write_json(LOG / 'start.json', common)
    received = []
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGUSR1):
        signal.signal(sig, lambda signum, frame: received.append(signum))
    action = None
    failures = 0
    reason = 'supervisor_error'
    env = {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}
    try:
        while time.monotonic() < until and not received:
            number += 1
            identity = f'{RUN}:{number:04d}'
            events = LOG / f'events-{number:04d}.jsonl'
            env["PM_INVOCATION"] = identity
            log.emit('invocation_started', cli_file=events.name, source=str(LOG),
                     resume=bool(thread), previous_invocation=f'{RUN}:{number-1:04d}' if number>1 else None, event_id=f'start:{identity}', invocation_id=identity,
                     requested_model=MODEL, reasoning_effort=EFFORT, role='repository_agent',
                     accounting_exclusive_home=True)
            collector = ResponseUsageCollector(log, codex_home=Path(env['CODEX_HOME']), cli_events=events,
                                               invocation_id=identity, model=MODEL, reasoning_effort=EFFORT,
                                               exclusive_home=True)
            monitor = audit.Transport(log, identity, events)
            invocation_start = time.monotonic()
            next_usage = 0
            def incident(kind, **fields):
                log.emit('supervisor_incident', invocation_id=identity, incident=kind, **fields)
            watchdog = Watchdog(Path(env['CODEX_HOME']), incident)
            action = None
            prompt = TASK / ('CONTINUE.txt' if thread else 'PROMPT.md')
            with tempfile.TemporaryFile() as stdin, events.open('wb') as stdout, \
                    (LOG / f'stderr-{number:04d}.log').open('wb') as stderr:
                stdin.write((f"At most {agents} agents including main ({agents-1} subagents maximum). "
                             f"Shared Isabelle slots: {slots}. No dedicated Probe or build slots.\n").encode())
                stdin.write(prompt.read_bytes())
                stdin.seek(0)
                process = subprocess.Popen(cli_args(thread, agents), stdin=stdin, stdout=stdout, stderr=stderr,
                                           cwd='/work', env=env, start_new_session=True)
                while process.poll() is None and time.monotonic() < until and not received:
                    collector.poll()
                    if time.monotonic() >= next_usage:
                        write_json(LOG / "usage-live.json", collector.live_usage())
                        next_usage = time.monotonic() + 30
                    monitor.poll()
                    audit.sample(log, identity)
                    action = watchdog.poll(no_running_checks)
                    if action:
                        break
                    if any(shutil.disk_usage(path).free < 15 * 2**30 or os.statvfs(path).f_favail < 10000
                           for path in ('/work', '/log')):
                        reason = 'storage_pressure'
                        break
                    write_json(LOG / 'status.json', {**common, 'status': 'running', 'invocation': number,
                               'thread_alerts': watchdog.alerts(),
                               'selected_targets': len(expected & selected_contracts()),
                               'remaining_seconds': max(0, int(until - time.monotonic())),
                               'observed_at': utc_now().isoformat(), 'usage': {**collector.summary(missing=True), 'provisional': True}})
                    time.sleep(min(5, max(0, until - time.monotonic())))
                if process.poll() is None:
                    cause = action or ("storage_pressure" if reason=="storage_pressure" else
                            "pause" if signal.SIGUSR1 in received else "signal" if received else "deadline")
                    log.emit("invocation_stop_requested", invocation_id=identity, cause=cause)
                    stop_agent_processes()
                code = process.wait(timeout=15)
            completed = code == 0 and not (action or received or time.monotonic() >= until or reason == "storage_pressure")
            summary = collector.finish('completed' if completed else 'interrupted')
            write_json(LOG / "usage-live.json", collector.live_usage())
            monitor.poll(final=True)
            audit.network_events(log, LOG, number, identity)
            log.emit('invocation_finished', event_id=f'end:{identity}', invocation_id=identity, returncode=code,
                     status="completed" if completed else "interrupted", accounting=summary)
            write_json(LOG / f'usage-{number:04d}.json', summary)
            stop_agent_processes()
            if action or code or received or reason=="storage_pressure" or time.monotonic()>=until:
                log.emit("invocation_stopped", invocation_id=identity, returncode=code,
                         cause=action or ("storage_pressure" if reason=="storage_pressure" else
                                "signal" if received else "deadline" if time.monotonic()>=until
                                else "process_exit"))
            if action == 'resource_drift':
                reason = action
                break
            if reason == 'storage_pressure':
                break
            if received or time.monotonic() >= until:
                reason = 'interrupted' if received else 'budget_exhausted'
                break
            if code or action:
                # Independent incidents separated by a productive interval get
                # their own retry budget. Never reset on a silent reconnect loop.
                if time.monotonic() - invocation_start >= 600 and summary.get('reported_responses', 0):
                    failures = 0
                failures += 1
                thread = thread or root_thread(events)
                if not thread or failures > 3:
                    reason = 'recovery_exhausted' if action else 'agent_error'
                    break
                time.sleep(min(2**failures, max(0, until-time.monotonic())))
                continue
            if expected <= selected_contracts() and verified_snapshot(expected, exact=True):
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
        if signal.SIGUSR1 in received and reason == 'interrupted':
            reason = 'paused'
        built = freeze_snapshot(expected)
        built_count = len(json.loads((LOG / "cutoff/built-selection.json").read_bytes())) if built else 0
        if not built and reason == 'full_submission_ready_for_audit':
            reason = 'snapshot_invalid'
        final = {**common, 'status': reason, 'invocations': number, 'finished_at': utc_now().isoformat(),
                 'selected_targets': len(expected & selected_contracts()), 'frozen_built_snapshot': built, 'built_targets': built_count,
                 'independent_audit': 'pending', 'remaining_seconds': max(0, int(until - time.monotonic()))}
        final["consumed_total_seconds"] = BUDGET - final["remaining_seconds"]
        if reason != "full_submission_ready_for_audit":
            jobs = [json.loads(p.read_bytes()) for p in (STATE/"jobs").glob("*.json")]
            write_json(LOG/"pending.json", dict(reason=reason,
                jobs=[j["id"] for j in jobs if j["state"] in ("queued","running")],
                consumed_seconds=final["consumed_total_seconds"], interrupted_tail_possible=bool(received or action)))
        try:
            usage, integrity = audit.finalize(log, LOG, Path(env["CODEX_HOME"]), STATE, deadline.timestamp())
            final["usage"] = usage
            current = audit.environment(LOG,config)
            changes = audit.compare(initial,current)
            write_json(LOG/"environment-end.json",current)
            final["environment_changes"] = changes
            final["missing_provenance"] = [key for key in ("image_digest","source_revision") if not initial.get(key)]
            final["log_integrity"] = ("review" if changes or final["missing_provenance"] or integrity["issues"] or
                integrity["unfinished"] or integrity["unidentified"] or integrity["open_slots"] or
                integrity["invocation_window_mismatches"] or not integrity["projection_ok"] or
                any(integrity["session_diff"].values()) or integrity["unknown_tail"] else "ok")
        except Exception as exc:
            final["log_integrity"] = "failed"
            final["logging_error"] = type(exc).__name__
            print("Campaign logging failure", type(exc).__name__, flush=True)
        write_json(LOG / 'result.json', final)
        write_json(LOG / 'status.json', final)
        files = [p for p in LOG.iterdir() if p.is_file() and p.suffix in (".json",".jsonl")
                 and not p.name.startswith("events-") and p.name != "archive.json"]
        timeline = STATE.parent / "timeline.jsonl"
        if not STATE.parent.is_symlink() and timeline.is_file() and not timeline.is_symlink():
            shutil.copyfile(timeline,LOG/"timeline.jsonl")
            files.append(LOG/"timeline.jsonl")
        files.extend(p for p in (LOG/"cutoff").rglob("*") if p.is_file() and not p.is_symlink())
        write_json(LOG / "archive.json", {str(p.relative_to(LOG)):audit.sha(p) for p in files})


if __name__ == '__main__':
    main()
