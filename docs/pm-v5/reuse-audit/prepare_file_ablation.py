"""Prepare an empty, protocol-only no-shared-proof-files arm. Never starts a run."""
import argparse
import hashlib
import json
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory


# Pin the original full-feature baseline, including the answer-free task and runner.
BASE_MANIFEST = "d0b71908094fe0f46f7503b0f1f23e8f933a24b4c57d564fc965f62e79dd312d"
HOST = {
    "launch.py": "6568647880974317caa89f084ced75948f015d284320f3fd3f5097316a234d28",
    "analysis/audit_spawn.py": "5fbb6af3ee66f20fadca51bfba7baa31c987ba42e569fe5c397524ca1737efbb",
    "analysis/campaign_profile.py": "b1f4909221935d3415497a4686463d8675c25a06fef08d052da7222ab65492df",
    "analysis/collaboration.py": "0aae411852fd31568e4b4e17c5f4b7610422cd52ab77e2d61442e91561017a64",
    "analysis/knowledge.py": "303a9fa09abc3f185e284f8f25af5ea9262c5faf8ff680d1eb625309cf303aef",
}
PROMPT = "task/PROMPT.md"
RESUME = "task/CONTINUE.txt"
EDITS = [
    ("""Send just the responsibility, directory, priority IDs or helper statement, relevant
handoff file if needed, and this instruction with NAME replaced:""",
     """Send just the responsibility, directory, priority IDs or helper statement,
a brief handoff in the message and this instruction with NAME replaced:"""),
    ("""For a proof file run ./pm artifact offer TARGET FILE, and on consumption use
./pm artifact read TARGET FILE. Add --candidate for a target-keyed JSON batch
or --batch BATCH.json to verify inclusion of a plain fragment in a candidate.
Use the consuming attempt and --target TARGET for pm draft. Keep sharing files
and messaging directly. Receipts give no proof credit.""",
     """Shared Proof Files are disabled for the entire run, including transfers and recovery.
Keep private files under /work/NAME for your own role. Never offer, request, read,
write, copy, link, execute, reference or pass another role's files, even through
scripts, temporary paths, shared scratch space, raw job inputs or state archives.
Do not exchange file paths or use ./pm artifact to hand off work. If accidental
exposure occurs, record shared_file and report the target via ./pm note.
Use the consuming attempt and --target TARGET for pm draft. Keep native messages,
the task board (including versioned share/draft), selected providers and the proof
library available through their normal interfaces. Receipts give no proof credit."""),
    ("""messages directly to peers, including the owning contract ID and file path for
useful facts. All processes share /work. Write your own scripts, proofs and
helper files in your domain directory. Leave pm, its state and checker code alone.""",
     """messages directly to peers with the owning contract ID and useful facts inline.
Write your own scripts, proofs and helper files in your domain directory.
Leave pm, its state and checker code alone."""),
    ("Record reusable progress in named files and summarize the next obligation in notes.",
     "Keep progress files private to your role and summarize the next obligation in notes."),
    ("promising helpers and providers. Read the complete file before relying on it.",
     "promising helpers and providers. Read the complete published item before relying on it."),
    ("./pm note per worker with the last target, candidate file, job ID and next step.",
     "./pm note per worker with the last target, candidate status, job ID and next step."),
]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inputs(source):
    manifest = source / "manifest.json"
    if sha(manifest) != BASE_MANIFEST:
        raise ValueError("Requires the unmodified reuse-001 frozen manifest")
    return json.loads(manifest.read_bytes())


def altered(source, name):
    text = (source / name).read_text()
    if name == RESUME:
        return text + ("\nShared Proof Files remain disabled. Re-read /task/PROMPT.md. "
                       "Keep files private to your role across handoffs and recovery.\n")
    for old, new in EDITS:
        if text.count(old) != 1:
            raise ValueError("Expected exactly one baseline instruction per replacement")
        text = text.replace(old, new)
    return text


def verify(source, stage):
    baseline = inputs(source)
    manifest = json.loads((stage / "manifest.json").read_bytes())
    expected = set(baseline) | set(HOST) | {"manifest.json"}
    actual = set()
    for p in stage.rglob("*"):
        if p.is_symlink():
            raise ValueError("Symlink in stage")
        if p.is_file():
            actual.add(str(p.relative_to(stage)))
    if actual != expected or manifest.keys() != baseline.keys():
        raise ValueError("Stage includes missing or unexpected files")
    if not (stage / "work/state/probe").is_dir() or not (stage / "log").is_dir():
        raise ValueError("Missing empty working directories")
    for name, original in {**baseline, **HOST}.items():
        path = stage / name
        if sha(source / name) != original:
            raise ValueError(f"Changed baseline input {name}")
        if name in (PROMPT, RESUME):
            if path.read_bytes() != altered(source, name).encode():
                raise ValueError(f"Unexpected protocol for {name}")
        elif sha(path) != original:
            raise ValueError(f"Arm changed non-protocol input {name}")
        if name in manifest and sha(path) != manifest[name]:
            raise ValueError(f"Stage checksum mismatch for {name}")
        if (path.stat().st_mode ^ (source / name).stat().st_mode) & 0o111:
            raise ValueError(f"Execute permissions changed for {name}")
    env = json.loads((source / "log/environment-manifest.json").read_bytes())
    return dict(stage=stage.name, baseline=source.name, baseline_manifest=BASE_MANIFEST,
                cohorts_sha256=sha(Path(__file__).with_name("historical_groups.json")),
                arm_manifest=sha(stage / "manifest.json"), config_reference=env["config"],
                image_reference=env["image_digest"], participants="same native runtime and shared UID",
                protocol="no cross-role proof files; board drafts, proof library and messaging retained",
                manifest_changes=sorted(k for k in baseline if manifest[k] != baseline[k]),
                manifest_unchanged=sum(manifest[k] == v for k,v in baseline.items()),
                phase="prepared", filesystem_isolation=False, host_scripts=HOST)


def stage_arm(source, output):
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    if output.resolve().is_relative_to(source.resolve()):
        raise ValueError("Stage must be outside the archived baseline")
    baseline = inputs(source)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp:
        stage = Path(temp) / output.name
        (stage / "work/state/probe").mkdir(parents=True)
        (stage / "log").mkdir()
        for name, checksum in {**baseline, **HOST}.items():
            src = source / name
            if src.is_symlink() or not src.resolve().is_relative_to(source.resolve()) or sha(src) != checksum:
                raise ValueError(f"Untrusted baseline input {name}")
            dst = stage / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            copy2(src, dst)
            if name in (PROMPT, RESUME):
                dst.write_text(altered(source, name))
        manifest = {name: sha(stage / name) for name in baseline}
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2))
        receipt = verify(source, stage)
        stage.rename(output)
    return receipt


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--verify-only", action="store_true", help="Check an existing, unstarted arm")
    args = cli.parse_args()
    print(json.dumps((verify if args.verify_only else stage_arm)(args.source, args.output),
                     indent=2, sort_keys=True))
