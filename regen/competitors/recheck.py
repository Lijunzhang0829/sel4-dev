"""Offline cold validation of a closed selection, partial only by explicit request."""
import argparse
import json
import shutil
from pathlib import Path
import subprocess
import tempfile

from run import ASSETS
from stage import prepare, digest, ZIP

SCRIPT = r"""
set -euo pipefail
mkdir -p /run/native-gate /agent-home/.isabelle/etc
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_NATIVE_SLOTS=4
export PM_AGENT=reconstruction
useradd -m -d /tmp/validator validator
chown -R validator /run/native-gate /work/state /work/files /agent-home
chmod o+x /root /root/.isabelle
runuser -u validator -- bash -se <<'CHECK'
set -o pipefail
./pm check-batch /selection.json --timeout 7200 | tee files/check
./pm accept "$(awk 'NR==1{print $1}' files/check)"
./pm build --full --timeout 7200
python3 - <<'PY'
from pathlib import Path
import json
repo = Path("state/refine/built").resolve().parent
manifest = json.loads((repo / "manifest.json").read_bytes())
assert manifest["inputs"] == json.loads(Path("/selection.json").read_bytes())
result = json.loads((repo / "result.json").read_bytes())
assert result["operation"] == "build" and result["status"] == "passed"
print(json.dumps(dict(build=result["run"], sources=manifest["files"])))
PY
CHECK
"""


def recheck(root, environment, output, archive=ZIP, partial=False):
    protocol = json.loads(environment.read_bytes())
    selection = root / "log/cutoff/selected.json"
    spec = root / "task/benchmark.json"
    manifest = json.loads((root / "manifest.json").read_bytes())
    index = json.loads((root / "log/archive.json").read_bytes())
    if digest(spec) != manifest["task/benchmark.json"] or digest(selection) != index["cutoff/selected.json"]:
        raise ValueError("cutoff input changed")
    launch = json.loads((root / "launch.json").read_bytes())
    if protocol["image"] not in launch["command"]:
        raise ValueError("different image")
    items = json.loads(selection.read_bytes())
    if not items:
        raise ValueError("nothing to recheck")
    targets = {row["id"] for row in json.loads(spec.read_bytes())["contracts"]}
    if not partial and set(items) != targets:
        raise ValueError("incomplete selection, use --partial for diagnostics only")
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp) / "clean"
        cfg = json.loads((root / "task/method.json").read_bytes())
        prepare(cfg["method"], spec, stage, cfg["agents"], archive)
        # Keep the original benchmark identity after the release validates all contract fields.
        shutil.copyfile(spec, stage / "task/benchmark.json")
        files = json.loads((root / "log/environment-manifest.json").read_bytes())["files"]
        for key, expected in files.items():
            for dest in ASSETS:
                if key.startswith(dest + "/"):
                    path = Path(protocol["mounts"][dest]) / key[len(dest)+1:]
                    if digest(path) != expected:
                        raise ValueError("different checker asset: " + key)
        cmd = ["docker", "run", "--rm", "--network", "none", "--memory", "24g",
               "--cpus", "8", "--tmpfs", "/work/state", "--tmpfs", "/work/files",
               "-w", "/work"]
        paths = {key: Path(protocol["mounts"][key]) for key in ASSETS}
        paths.update({"/work": stage / "work", "/task": stage / "task", "/selection.json": selection})
        for target, path in paths.items():
            if not path.exists():
                raise FileNotFoundError(path)
            cmd.extend(["-v", f"{path.resolve()}:{target}:ro"])
        script = SCRIPT.replace("build --full", "build") if partial else SCRIPT
        cmd.extend([protocol["image"], "bash", "-c", script])
        result = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        print(result.stdout)
        result.check_returncode()
        receipt = dict(full=not partial, verified=sorted(items), selection_sha256=digest(selection),
                       benchmark_sha256=digest(spec), image=protocol["image"],
                       receipt=json.loads(result.stdout.splitlines()[-1]))
        with output.open("x") as f:
            json.dump(receipt, f, indent=2)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("environment", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--archive", type=Path, default=ZIP)
    cli.add_argument("--partial", action="store_true", help="diagnostic only")
    recheck(**vars(cli.parse_args()))
