"""Prepare an answer-free workspace for the isolated Codex campaign runner."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile


def benchmark(source):
    data = json.loads(source.read_bytes())
    rows = []
    for i, c in enumerate(data["contracts"], 1):
        if "exact_statement" in c:
            item = dict(id=f"c{i:04d}", source_id=c["contract_id"], name=c["name"],
                        statement=c["exact_statement"], context=c["contract_owned_context"])
        else:
            item = {k: c[k] for k in ("id", "name", "statement", "context")}
            item["source_id"] = c.get("source_id", item["id"])
        if not re.fullmatch(r"c[0-9]{4,}", item["id"]) or not item["statement"].strip():
            raise ValueError("Invalid fixed target")
        if not isinstance(item["context"], list) or not all(isinstance(x, str) for x in item["context"]):
            raise ValueError("Expected a list of context openings")
        rows.append(item)
    if not rows or any(len({c[k] for c in rows}) != len(rows) for k in ("id", "source_id")):
        raise ValueError("Empty or duplicate target set")
    base = "Semantic_Base.Semantic_Root"
    if data.get("base_import", base) != base or any(
            p["generated_import"] != base for p in data.get("context_profiles", [])):
        raise ValueError("Expected Semantic_Base")
    result = dict(contracts=rows, base_import=base, source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    result["benchmark_id"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return result


COMMON = {
    "work": ("manager.py probe_manager.py schedule.py heaps.py routing.py health.py pmtrace.py native.py "
             "probe probe-server probe.ML batch.ML resident.ML"),
    "task": "capacity.py agent_harness_campaign.py launch.sh bin/isabelle bin/native-gate",
    "task/prewarm": "start.py load.py",
    "tooling/vero/isabelle": "response_usage.py usage_audit.py telemetry.py campaign_log.py watchdog.py",
}


def sources():
    for folder, files in COMMON.items():
        src = "prewarm" if folder == "task/prewarm" else folder
        for name in files.split():
            yield folder + "/" + name, src + "/" + name


BASIC = {"work/pm": "basic/pm", "task/PROMPT.md": "basic/PROMPT.md",
         "task/CONTINUE.txt": "basic/CONTINUE.txt"}


def prepare(source, output):
    return _stage(source, output, BASIC)


def _stage(source, output, overlay, configure=None):
    files = dict(sources())
    if files.keys() & overlay.keys():
        raise ValueError("Cannot replace a common verifier")
    files.update(overlay)
    spec = benchmark(source)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise FileExistsError(output)
    here = Path(__file__).parent
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        root = Path(tmp) / "stage"
        for dest, src in files.items():
            target = root / dest
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(here / src, target)
        if overlay == BASIC:
            (root / "task/verification-only").write_text("1\n")
        (root / "task/benchmark.json").write_text(json.dumps(spec, indent=2))
        if configure:
            configure(root / "task")
        (root / "work/state/probe").mkdir(parents=True)
        (root / "log").mkdir()
        (root / "manifest.json").write_text(json.dumps({
            str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}, indent=2))
        root.rename(output)
    return len(spec["contracts"])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path, help="frozen repository-planning-input.json or benchmark.json")
    cli.add_argument("output", type=Path, help="new staging directory")
    args = cli.parse_args()
    print("Prepared", prepare(args.source, args.output), "fixed targets in", args.output)
