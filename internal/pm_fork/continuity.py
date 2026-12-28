"""Compare an archived campaign with a single-use, disconnected prewarm branch."""
from argparse import ArgumentParser, Namespace
from collections import Counter
import json
from pathlib import Path

from regen.v5.analysis.archive import load, unique
from regen.v5.analysis.model import Report
from regen.v5.tooling.vero.isabelle.campaign_log import checkpoint_files

from .__main__ import run
from .store import digest, encode, require


def prefix(original, restored):
    require(restored.startswith(original), "History changed during recovery")
    tail = [json.loads(line) for line in restored[len(original):].splitlines()]
    require(tail and tail[0]["event_type"] == "container_restarted", "Missing restart boundary")
    allowed = {"gate_queued", "gate_acquired", "gate_released", "heap_verified", "resident_ready",
               "resident_started", "resident_stopped", "resident_released", "heap_loaded"}
    for event in tail[1:]:
        kind = event["event_type"]
        if kind in {"probe_queued", "probe_acquired", "probe_started", "probe_finished"}:
            require(event.get("agent_id") == "reconstruction" and
                    event.get("probe_purpose") == "diagnostic", "Unexpected probe after checkpoint")
        else:
            require(kind in allowed, "This audit accepts prewarm-only branches: " + kind)
    return [json.loads(line) for line in restored[:len(original)].splitlines()], Counter(
        e["event_type"] for e in tail)


def draft_index(root):
    return {file.name: digest(file.read_bytes()) for file in (root/"work/state/refine/drafts").glob("*.json")}


def compare(vault, source, stage, groups=None):
    receipt = run(Namespace(op="check", vault=vault, stage=stage))
    cp = json.loads((stage/"log/resume.json").read_bytes())
    reconstruction = json.loads((stage/"log/reconstruction.json").read_bytes())
    for folder in (source/"log", stage/"parent-log"):
        require(digest((folder/"archive.json").read_bytes()) == cp["previous_archive_sha256"],
                "Different archive")
    state = stage/"work/state/refine"
    files = checkpoint_files(state, stage/"agent-home/.codex")
    require(digest(encode(files)) == cp["internal_state"], "Changed jobs or sessions")
    for name in ("board", "selected"):
        for folder in (state, source/"work/state/refine"):
            require(digest((folder/(name+".json")).read_bytes()) == cp[name+"_sha256"], "Changed " + name)
    drafts = draft_index(source)
    require(drafts == draft_index(stage), "Changed draft files")
    expected = Report(**load(source, groups)).run()
    inputs = load(stage, groups, parent=True)
    rows, tail = prefix((source/"log/timeline.jsonl").read_bytes(), (stage/"work/state/timeline.jsonl").read_bytes())
    inputs["events"] = unique(rows, cp["run_id"])
    inputs["selected"] = json.loads((state/"selected.json").read_bytes())
    actual = Report(**inputs).run()
    for k in expected:
        require(encode(expected[k]) == encode(actual[k]), "Changed collaboration evidence: " + k)
    return dict(snapshot=receipt["snapshot"], seconds=receipt["seconds"], charged=reconstruction["charged_seconds"],
                verified=receipt["verified"], drafts=len(drafts), evidence=digest(encode(actual)),
                records={k:len(v) for k, v in actual.items() if k != "summary"},
                source_events=actual["summary"]["events"], excluded_recovery_events=tail)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    for key in ("vault", "source", "stage"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--groups", type=Path)
    print(json.dumps(compare(**vars(parser.parse_args())), indent=2))
