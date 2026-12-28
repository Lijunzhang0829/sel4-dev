"""Run finitely many v5 segments. The final checkpoint stays paused."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time

from .launch import launch, require


# Recheck the actual process and live status in the container. PID 1 is initially
# a shell, then possibly prewarm/start.py. Only the v5 supervisor handles USR1.
_PAUSE = r"""
import json, os, pathlib, signal, sys
cmd = pathlib.Path('/proc/1/cmdline').read_bytes().rstrip(b'\x00').split(b'\x00')
if not (os.path.basename(cmd[0]) == b'python3' and
        cmd[1:] == [b'-B', b'/task/agent_harness_campaign.py']):
    raise SystemExit('Expected v5 supervisor as PID 1')
status = json.loads(pathlib.Path('/log/status.json').read_bytes())
if status['run_id'] != sys.argv[1]:
    raise SystemExit('Changed campaign identity')
if status['status'] == 'running' and status['remaining_seconds'] > 0:
    mask = next(line.split()[1] for line in pathlib.Path('/proc/1/status').read_text().splitlines()
                if line.startswith('SigCgt:'))
    if not int(mask, 16) & (1 << (signal.SIGUSR1 - 1)):
        raise SystemExit('Supervisor is not handling USR1')
    os.kill(1, signal.SIGUSR1)
    print('requested')
"""


def _read(path):
    return json.loads(path.read_bytes())


def _state(run):
    cid = run["container_id"]
    require(re.fullmatch("[a-f0-9]{64}", cid), "Expected an immutable Docker ID")
    meta, = json.loads(subprocess.check_output(["docker", "inspect", "--type=container", cid]))
    labels = meta["Config"]["Labels"] or {}
    require(meta["Id"] == cid and meta["Name"] == "/" + run["container"]
            and meta["Image"] == run["image"]
            and labels.get("pm.internal-fork") == "1"
            and labels.get("pm.fork-source") == run["source_container"],
            "Container is not the internal fork just launched")
    return meta["State"]


def _due(status, cp, interval):
    if status.get("status") != "running":
        return False
    require(status["run_id"] == cp["run_id"] and status["budget_seconds"] == cp["budget_seconds"]
            and status["invocation"] > cp["invocations"], "Unexpected supervisor state")
    # segment_budget_seconds excludes all previously charged work, including
    # this segment's reconstruction. Poll granularity is bounded by v5 status.
    budget = status["segment_budget_seconds"]
    remaining = status["remaining_seconds"]
    require(0 <= remaining <= budget <= cp["budget_seconds"] - cp["consumed_seconds"],
            "Invalid segment budget")
    return budget > interval and remaining > 0 and budget - remaining >= interval


def _monitor(stage, run, cp, interval):
    # Finalization and initialization may extend past the active budget.
    # A transport error or timeout NEVER authorizes a second launch or a kill.
    deadline = time.monotonic() + run["remaining_seconds"] + 900
    requested = False
    status = stage/"log/status.json"
    while True:
        state = _state(run)
        if state["Status"] == "exited":
            require(state["ExitCode"] == 0, f"Segment failed. Inspect {stage}/log")
            result = _read(stage/"log/result.json")
            require(result["run_id"] == cp["run_id"]
                    and result["budget_seconds"] == cp["budget_seconds"]
                    and 0 <= result["remaining_seconds"] < run["remaining_seconds"],
                    "Unexpected final budget or run")
            return result, requested
        require(state["Status"] == "running", f'Unexpected container state {state["Status"]}')
        if time.monotonic() >= deadline:
            raise TimeoutError(f'Monitor timed out. Inspect {run["container_id"]} before continuing')
        if not requested and status.is_file() and _due(_read(status), cp, interval):
            try:
                response = subprocess.check_output(
                    ["docker", "exec", run["container_id"], "python3", "-I", "-B",
                     "-c", _PAUSE, cp["run_id"]], text=True)
                requested = response.strip() == "requested"
            except subprocess.CalledProcessError:
                if _state(run)["Status"] != "exited":
                    raise
        time.sleep(5)


def periodic(stage, vault, *, interval, count=1, live=False, auth_file=None):
    """Launch only fresh internal forks. Never adopt or signal an existing run."""
    require(type(interval) is int and interval > 0 and type(count) is int and count > 0,
            "Expected positive integer interval and count")
    require(bool(auth_file) == live, "Only --live with --auth-file can use credentials")
    stage, vault = Path(stage).resolve(strict=True), Path(vault).resolve()
    plan = launch(stage)
    journal = stage.with_name(stage.name + ".periodic.jsonl")
    plan.update(interval=interval, max_segments=count, journal=str(journal))
    if not live:
        return plan
    from .snapshot import capture, fork
    from .store import store
    require(not stage.is_relative_to(vault) and not vault.is_relative_to(stage),
            "Keep the snapshot vault outside the experiment")
    with store(vault, write=True):
        pass  # Verify the vault before spending any live budget.
    first = stage
    original = _read(stage/"log/resume.json")
    consumed = original["consumed_seconds"]
    parent = original.get("internal_snapshot")
    with journal.open("x", encoding="utf8") as out:
        def record(event, **data):
            print(json.dumps(dict(event=event, stage=str(stage), segment=segment,
                                  parent_snapshot=parent, **data)), file=out, flush=True)
            os.fsync(out.fileno())

        for segment in range(1, count+1):
            cp = _read(stage/"log/resume.json")
            require(cp.get("internal_snapshot") == parent and
                    all(cp[key] == original[key] for key in
                        ("run_id", "budget_seconds", "thread_id", "benchmark_sha256"))
                    and cp["consumed_seconds"] == consumed, "Broken fork lineage")
            run = launch(stage, live=True, auth_file=auth_file)
            record("launched", **run)
            result, requested = _monitor(stage, run, cp, interval)
            remaining = result["remaining_seconds"]
            consumed = result["budget_seconds"] - remaining
            summary = dict(status=result["status"], remaining_seconds=remaining,
                           selected_targets=result["selected_targets"])
            record("finished", **summary)
            require(result["status"] in ("paused", "budget_exhausted",
                                         "full_submission_ready_for_audit"),
                    f"Unexpected stop. Inspect {stage}/log/result.json")
            receipt = capture(stage, vault)
            record("checkpoint", snapshot=receipt["snapshot"])
            summary.update(snapshot=receipt["snapshot"])
            if result["status"] != "paused" or not requested or not remaining or segment == count:
                break
            parent = receipt["snapshot"]
            stage = first.with_name(f"{first.name}-s{segment+1:03d}")
            fork(vault, parent, stage, context='recorded' if 'internal_resident' in cp else 'full')
    return dict(journal=str(journal), segments=segment, last_stage=str(stage), **summary)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("stage", type=Path)
    ap.add_argument("vault", type=Path)
    ap.add_argument("--interval", type=int, required=True, help="Active seconds after reconstruction")
    ap.add_argument("--count", type=int, default=1, help="Maximum number of live segments")
    ap.add_argument("--live", action="store_true", help="Allow paid model sessions")
    ap.add_argument("--auth-file", type=Path)
    print(json.dumps(periodic(**vars(ap.parse_args())), indent=2))


if __name__ == "__main__":
    main()
