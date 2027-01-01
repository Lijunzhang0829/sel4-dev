"""Launch a prepared Basic stage with read-only tools. No prior run state is mounted."""
import argparse
import json
import os
from pathlib import Path
import subprocess

from stage import HERE, digest

ASSETS = ("/workspace/verification/isabelle", "/sel4-project/verification/l4v",
          "/semantic-base", "/parent-heaps")


def run(root, environment, smoke, seconds, home):
    protocol = json.loads(environment.read_bytes())
    root = root.resolve()
    manifest = root / "manifest.json"
    expected = json.loads(manifest.read_bytes())
    actual = {str(p.relative_to(root)): digest(p) for p in root.rglob("*")
              if p.is_file() and p != manifest}
    if expected != actual or any(p.is_symlink() for p in root.rglob("*")):
        raise ValueError("modified stage or non-fresh run")
    method = json.loads((root / "task/method.json").read_bytes())
    image = protocol["image"]
    cmd = ["docker", "run", "--rm", "--network", "none" if smoke else "host",
           "--cpus", "8" if smoke else "16", "--memory", "24g" if smoke else "34g",
           "--memory-swap", "24g" if smoke else "34g", "--pids-limit", "4096",
           "--shm-size", "1g", "-w", "/work"]

    def mount(path, dest, mode="ro"):
        if not path.exists():
            raise FileNotFoundError(path)
        cmd.extend(["-v", f"{path.resolve()}:{dest}:{mode}"])

    for dest in ASSETS:
        mount(Path(protocol["mounts"][dest]), dest)
    for sub in ("work", "task", "tooling"):
        mount(root / sub, "/internal/tooling" if sub == "tooling" else "/" + sub)
    for sub in ("work/files", "work/state", "log"):
        mount(root / sub, "/" + sub, "rw")
    if smoke:
        if json.loads((root / "task/benchmark.json").read_bytes())["source_sha256"] != digest(HERE / "tiny.json"):
            raise ValueError("smoke only supports tiny.json")
        mount(HERE / "smoke.sh", "/smoke.sh")
        cmd.extend([image, "bash", "/smoke.sh", method["method"]])
    else:
        if not home or not (home / ".codex/auth.json").is_file() or home.resolve() == Path.home():
            raise ValueError("supply a fresh isolated --home containing only .codex/auth.json")
        if {str(p.relative_to(home)) for p in home.rglob("*")} != {".codex", ".codex/auth.json"}:
            raise ValueError("home must contain only .codex/auth.json")
        mount(Path(protocol["mounts"]["/runtime"]), "/runtime")
        mount(home, "/agent-home", "rw")
        (home / ".isabelle").mkdir()
        for name in ("http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
            if name in os.environ:
                cmd.extend(["-e", name])
        env = dict(HARNESS_UID=os.getuid(), HARNESS_GID=os.getgid(), CAMPAIGN_ID=root.name,
                   CAMPAIGN_SECONDS=seconds, PM_NATIVE_SLOTS=4, PM_MAX_AGENTS=method["agents"],
                   PM_ARM="codex", PM_IMAGE_DIGEST=image, PM_REVISION=digest(manifest))
        for k, v in env.items():
            cmd.extend(["-e", f"{k}={v}"])
        cmd.extend([image, "bash", "/task/launch.sh"])
    with (root / "launch.json").open("x") as out:
        json.dump(dict(method=method["method"], smoke=smoke, command=cmd,
                       manifest=digest(manifest)), out, indent=2)
    subprocess.run(cmd, check=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("environment", type=Path, help="trusted local JSON with image and mounts")
    cli.add_argument("--smoke", action="store_true", help="offline tiny fixture, no model")
    cli.add_argument("--seconds", type=int, default=43200)
    cli.add_argument("--home", type=Path, help="fresh disposable Codex home parent for live mode")
    run(**vars(cli.parse_args()))
