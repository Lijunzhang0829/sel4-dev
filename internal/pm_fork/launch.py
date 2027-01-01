"""Plan a local v5 fork. A real model run always requires --live and --auth-file."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


ASSETS = ("/parent-heaps", "/semantic-base", "/sel4-project/verification/l4v",
          "/workspace/verification/isabelle", "/runtime")
POLICIES = {
    "PM_PERIODIC_BUILD", "PM_FINAL_VALIDATION_SECONDS", "PM_NEGATIVE_FACT_CACHE",
    "PM_COMMAND_TIMEOUT", "PM_QUOTA_DRAIN_SECONDS", "PM_SCHEDULER", "PM_PROBE_POLICY",
    "PM_HEAP_STRATEGY", "PM_RECOVERY_HEAP", "PM_STEP_CACHE", "PM_RETIREMENT",
    "PM_KNOWLEDGE_DEMAND", "PM_REPOSITORY_RANKING", "PM_ORDER_BY_CONTEXT",
    "PM_PROVIDER_UPDATES", "PM_REUSE_ADVICE", "PM_ELASTIC_PROBE", "PYTHONHASHSEED",
}
PROXY = {"http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def mount(args, src, dst, writable=False):
    require(src.exists() and src.resolve() == src and "," not in str(src),
            f"Missing or ambiguous bind source for {dst}")
    args.extend(["--mount", f"type=bind,src={src},dst={dst}" + ("" if writable else ",readonly")])


def plan(stage, cp, prior, name, *, prewarm=False, auth_file=None):
    """Only the fork's work, log and isolated home are writable host mounts."""
    require(prior["Id"] == cp["previous_container"], "Source container mismatch")
    image = prior["Image"]
    require(re.fullmatch("sha256:[a-f0-9]{64}", image) and
            image == cp.get("image_digest", image), "Container image mismatch")
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]+", name) and
            name == cp["container"] and name != prior["Name"].lstrip("/"),
            "Use the staged container name, distinct from the original")
    original = dict(x.split("=", 1) for x in prior["Config"]["Env"] if "=" in x)
    require(original["CAMPAIGN_ID"] == cp["run_id"] and
            original.get("PM_IMAGE_DIGEST", image) == image, "Source campaign mismatch")
    require(0 < cp["consumed_seconds"] < cp["budget_seconds"], "Invalid active budget")
    require(not any((stage/"log"/k).exists() for k in ("start.json", "status.json", "result.json")),
            "Already started. Stage a fresh branch")
    mounts = {m["Destination"]: m for m in prior["Mounts"]}
    for m in mounts.values():
        if m["RW"]:
            src = Path(m["Source"]).resolve()
            require(not stage.is_relative_to(src) and not src.is_relative_to(stage),
                    "Fork overlaps a writable source mount")
    args = ["docker", "run", "--detach", "--pull=never", "--name", name,
            "--label", "pm.internal-fork=1", "--label", "pm.fork-source=" + prior["Id"]]
    host = prior["HostConfig"]
    network = "none" if prewarm else host["NetworkMode"]
    require(network in ("none", "host", "bridge", "default"), "Unsupported source network")
    args += ["--network", network]
    for key, option in (("Memory", "--memory"), ("MemorySwap", "--memory-swap"),
                        ("PidsLimit", "--pids-limit"), ("CpuPeriod", "--cpu-period"),
                        ("CpuQuota", "--cpu-quota"), ("CpusetCpus", "--cpuset-cpus")):
        if host.get(key):
            args += [option, str(host[key])]
    if host.get("NanoCpus"):
        args += ["--cpus", str(host["NanoCpus"] / 1e9)]
    for dest in (*ASSETS, "/foundation-cache"):
        if (dest == "/foundation-cache" and dest not in mounts) or (prewarm and dest == "/runtime"):
            continue
        asset = mounts.get(dest)
        require(asset and not asset["RW"] and asset["Type"] == "bind",
                f"Expected read-only source asset {dest}")
        mount(args, Path(asset["Source"]), dest)
    for d in ("work", "log", "agent-home", "task", "tooling"):
        require((stage/d).is_dir(), f"Missing fork directory {d}")
        mount(args, stage/d, "/internal/tooling" if d == "tooling" else "/" + d,
              writable=d in ("work", "log", "agent-home"))
    codex = stage/"agent-home/.codex"
    require(codex.is_dir() and codex.resolve() == codex and
            not os.path.lexists(codex/"auth.json"), "Require a private credential-free staged home")
    uid, gid = int(original["HARNESS_UID"]), int(original["HARNESS_GID"])
    require(uid > 0 and gid > 0 and codex.stat().st_uid == uid,
            "Staged Codex home owner mismatch")
    env = {k: original[k] for k in POLICIES if k in original}
    if cp.get("internal_engine") == "current":
        if "probe_policy" in cp.get("scheduling", {}):
            env.setdefault("PM_PROBE_POLICY", cp["scheduling"]["probe_policy"])
        for key in ("PM_KNOWLEDGE_DEMAND","PM_REPOSITORY_RANKING"):
            env.pop(key, None)
        require(not {"knowledge_demand","repository_ranking"}.intersection(cp.get("scheduling",{})),
                "Restage this branch with the current supervisor")
    revision = hashlib.sha256(json.dumps(cp["tools"], sort_keys=True).encode()).hexdigest()
    if cp.get('internal_route') == 'auto-v4':
        env['PM_CONTROLLED_ROUTE'] = 'auto-v4'
        if 'internal_queue_workers' in cp:
            require(cp['internal_queue_workers'] == cp['native_slots'], 'Unexpected queue worker count')
            env['PM_QUEUE_WORKERS'] = cp['internal_queue_workers']
    env.update(CAMPAIGN_ID=cp["run_id"], CAMPAIGN_SECONDS=cp["budget_seconds"],
               PM_MAX_AGENTS=cp["agent_threads"], PM_NATIVE_SLOTS=cp["native_slots"],
               PM_CHECKER_POLICY=cp["checker_policy"], PM_ARM=cp["arm"],
               PM_REVISION="internal-fork." + revision, PM_IMAGE_DIGEST=image,
               HARNESS_UID=uid, HARNESS_GID=gid)
    for key, value in cp.get("heap_policy", {}).items():
        require(key in ("max_count", "max_gib", "min_reuse"), "Unknown heap policy")
        env["PM_HEAP_" + key.upper()] = value
    if prewarm:
        require(not auth_file and cp["checker_policy"] == "choice" and cp["verified_targets"] > 0,
                "Offline prewarm needs a nonempty choice checkpoint without credentials")
        require((stage/"task/prewarm/start.py").is_file(), "Stage the v5 prewarm launcher first")
        # Replace both model entry points. The original prewarm process charges
        # and verifies its receipt before exec'ing the offline supervisor stub.
        mount(args, Path(__file__).resolve(), "/task/agent_harness_campaign.py")
        command = ["bash", "-ec", """mkdir -p /runtime
cat > /runtime/codex <<'STUB'
#!/bin/sh
[ "$1" = --version ] || exit 1
echo offline-prewarm
STUB
chmod 755 /runtime/codex
exec bash /task/launch.sh"""]
    else:
        env.update({k: original[k] for k in PROXY if k in original})
        if auth_file:
            auth = Path(auth_file).resolve(strict=True)
            require(auth.is_file() and auth.stat().st_size and not auth.is_relative_to(stage),
                    "Supply an external Codex credential file")
            mount(args, auth, "/agent-home/.codex/auth.json")
        command = ["bash", "/task/launch.sh"]
    if 'internal_hot' in cp:
        from .hot import attach
        attach(stage, cp, args, env)
    for key in sorted(env):
        args.extend(["--env", key])
    return args + [image, *command], {k: str(v) for k, v in env.items()}


def verify_inputs(stage, cp, prior):
    from regen.v5.tooling.vero.isabelle.campaign_log import sha, checkpoint_files
    from .store import digest, encode
    require(stage.stat().st_uid==os.getuid() and not stage.stat().st_mode & 0o077,
            "Require a private branch directory")
    files = checkpoint_files(stage/"work/state/refine",stage/"agent-home/.codex")
    require(cp.get("internal_state")==digest(encode(files)), "Changed session or queued job")
    archive = stage/"parent-log"
    require(sha(archive/"archive.json")==cp["previous_archive_sha256"], "Changed parent archive")
    manifest = archive/"environment-manifest.json"
    require(sha(manifest)==json.loads((archive/"archive.json").read_bytes())[manifest.name],
            "Changed parent environment")
    mounts = {m["Destination"]:Path(m["Source"]) for m in prior["Mounts"]}
    for name, expected in json.loads(manifest.read_bytes())["files"].items():
        for dest in ASSETS:
            if name.startswith(dest+"/"):
                rel = Path(name).relative_to(dest)
                actual = mounts[dest]/rel
                require(actual.resolve().is_relative_to(mounts[dest]) and sha(actual)==expected,
                        "Changed read-only asset: "+name)
                break


def launch(stage, *, source_container=None, name=None, live=False, auth_file=None,
           preflight=False, prewarm=False):
    """Return a safe summary. Offline validation always precedes actual launch."""
    require(sum((live, prewarm, preflight)) <= 1, "Select one action")
    require(bool(auth_file) == live, "Only --live with --auth-file can use credentials")
    stage = Path(stage).resolve(strict=True)
    cp = json.loads((stage/"log/resume.json").read_bytes())
    from .planning import verify
    verify(stage, cp)
    source = source_container or cp["previous_container"]
    require(re.fullmatch("[a-f0-9]{64}", cp["previous_container"]) and
            re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]*", source), "Invalid source container")
    prior, = json.loads(subprocess.check_output(["docker", "inspect", "--type=container", source]))
    name = name or stage.name
    command, env = plan(stage, cp, prior, name, prewarm=prewarm, auth_file=auth_file)
    report = dict(container=name, image=prior["Image"], source_container=prior["Id"],
                  action="live" if live else "prewarm" if prewarm else "preflight" if preflight else "plan",
                  remaining_seconds=cp["budget_seconds"] - cp["consumed_seconds"],
                  slots=cp["native_slots"], agents=cp["agent_threads"], engine=env["PM_REVISION"])
    if live or prewarm or preflight:
        from regen.v5.preflight import preflight as check
        check(stage)
        verify_inputs(stage, cp, prior)
    if live or prewarm:
        report["container_id"] = subprocess.check_output(
            command, env={**os.environ, **env}, text=True).strip()
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("stage", type=Path)
    ap.add_argument("--source-container")
    ap.add_argument("--name")
    ap.add_argument("--auth-file", type=Path)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Start a paid online model run")
    mode.add_argument("--preflight", action="store_true", help="Run the offline v5 ledger checks")
    mode.add_argument("--prewarm", action="store_true",
                      help="Consume this disposable fork for offline Isabelle reconstruction")
    print(json.dumps(launch(**vars(ap.parse_args())), indent=2))


if __name__ == "__main__":
    if Path(__file__) == Path("/task/agent_harness_campaign.py"):
        receipt = json.loads(Path("/log/reconstruction.json").read_bytes())
        require(receipt["status"] == "reconstruction_verified", "Missing verified receipt")
        print("Offline reconstruction verified")
    else:
        main()
