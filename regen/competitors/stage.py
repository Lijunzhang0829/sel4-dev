"""Prepare a fresh, answer-free competitor stage from the pinned Basic zip."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ZIP = HERE.parents[1] / "reports/pm-internal/harness-basic-fixed-0ec74341/harness-basic-fixed-v5.zip"
PIN = "19b46a68484c9158bd77774002a2114a23598adf828c0a26f99c44bab7d6f6e1"


def digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare(method, source, output, count=8, archive=ZIP, prices=None):
    if digest(archive) != PIN:
        raise ValueError("wrong Basic release")
    if output.exists():
        raise FileExistsError(output)
    if method not in ("alpha", "hunt") or count < (5 if method == "alpha" else 2):
        raise ValueError("alpha needs >=5 agents, hunt >=2")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        root = Path(tmp)
        stage = root / "stage"
        subprocess.run(["unzip", "-q", archive.resolve()], cwd=root, check=True)
        subprocess.run([sys.executable, "-E", "-B", "-s", "-m", "regen.v5.base",
                        source.resolve(), stage], cwd=root, check=True)
        task = stage / "task"
        data = json.loads((task / "benchmark.json").read_bytes())
        targets = [c["id"] for c in data["contracts"]]
        config = dict(method=method, benchmark=data["benchmark_id"], targets=targets,
                      agents=count, basic_zip=PIN)
        if method == "alpha":
            if prices:
                raise ValueError("prices only apply to hunt")
            leads = 2 if count >= 7 else 1
            roles = dict(root="orchestrator", architect="architect", integrator="integrator")
            roles.update({f"lead{i+1}": "lead" for i in range(leads)})
            roles.update({f"w{i+1}": "worker" for i in range(count-len(roles))})
        else:
            roles = {f"h{i+1}": "hunter" for i in range(count)}
            values = json.loads(prices.read_bytes()) if prices else dict.fromkeys(targets, 1000)
            if set(values) != set(targets) or not all(type(v) is int and v > 0 for v in values.values()):
                raise ValueError("need positive integer prices for all and only frozen targets")
            config.update(prices=values, wallet=1000)
        config["roles"] = roles
        (task / "method.json").write_text(json.dumps(config, indent=2))
        shutil.copyfile(HERE / "coord.py", task / "coord.py")
        rules = (HERE / (method + ".md")).read_text()
        (task / "METHOD.md").write_text(rules)
        instruction = ("\nMandatory frozen method overlay. Use the supplied coordination CLI only "
                       "for method operations. Never call pm accept directly. Do not edit the ledger. "
                       "Read /task/METHOD.md before acting and pass the rules to every agent. "
                       "Use only these logical actor IDs: " + json.dumps(roles) + ".\n")
        for file in ("PROMPT.md", "CONTINUE.txt"):
            with (task / file).open("a") as f:
                f.write(instruction + rules)
        manifest = stage / "manifest.json"
        manifest.write_text(json.dumps({str(p.relative_to(stage)): digest(p)
                                       for p in sorted(stage.rglob("*")) if p.is_file() and p != manifest}, indent=2))
        stage.rename(output)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("method", choices=["alpha", "hunt"])
    cli.add_argument("source", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--agents", dest="count", type=int, default=8)
    cli.add_argument("--archive", type=Path, default=ZIP)
    cli.add_argument("--prices", type=Path)
    prepare(**vars(cli.parse_args()))
