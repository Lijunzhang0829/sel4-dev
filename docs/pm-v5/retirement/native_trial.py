"""Run three fresh, network-disabled PM workspaces. No model, campaign or historical proofs.

python3 docs/pm-v5/retirement/native_trial.py CHECKER_ASSETS FOUNDATION_SEED > native-trial.json
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

HELPER = "pmretirementbridge"
GOAL = "(n::nat) + 1 = Suc n"
PROOF = f"by (rule {HELPER})"
DEP = ("--dep", "c0001")
SHELL = r"""
cp -r /stage/work /work
cp -r /stage/task /task
cd /work
mkdir -p /run/native-gate /agent-home/.isabelle/etc
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_AGENT=main PM_ATTEMPT=trial PYTHONPATH=/stage/tooling
python3 -B prepare_facts.py > seed.json
exec python3 -B /trial.py --inside
"""


def pm(*args, body=None):
    return subprocess.check_output(["./pm", *args], text=True, input=body)


def find(*args):
    return json.loads(pm("find", "--target", "c0003", *args))


def scoped():
    fact, = find("--fact", HELPER, *DEP)["results"]
    assert fact["status"] == "finished" and fact["backend"] == "isabelle", fact
    assert fact["providers"][0]["scope"] == "direct" and fact["hits"][0]["name"] == HELPER
    Path("open").write_text(f'lemma trial: "{GOAL}"\nproof -\n have derived: "{GOAL}" {PROOF}\n')
    local = find("--local", "--context", "open", *DEP)
    assert local["status"] == "finished" and local["probe_status"] == "partial", local
    assert any(h["name"] == "derived" and h["origin"] == "local" for h in local["hits"])
    assert not local["publishable"] and not fact["publishable"]
    # Even after a successful scoped lookup, a proof without the import must fail.
    missing = subprocess.run(["./pm", "probe", "c0003"], text=True, input=PROOF, capture_output=True)
    assert missing.returncode == 1 and " error " in missing.stdout and HELPER in missing.stdout, missing
    proof = pm("probe", "c0003", *DEP, body=PROOF)
    assert proof.split()[1] == "finished", proof
    return dict(scoped_fact=fact["hits"][0]["preview"], local=[h["name"] for h in local["hits"]],
                without_dep=missing.stdout.split()[1], with_dep=proof.split()[1])


def trial():
    from vero.isabelle.campaign_log import audit_timeline, lines
    policy = os.getenv("PM_RETIREMENT", "K0")
    timeline = Path("state/timeline.jsonl")
    selection = Path("state/refine/selected.json")
    seed = json.loads(Path("seed.json").read_text())
    assert seed["source"] == "seed", seed
    pm("plan", "main")
    checks = []

    def check(target, proof, *args):
        run = pm("check", target, "-", *args, body=proof).split()[0]
        result = json.loads(pm("inspect", run))
        assert result["status"] == "passed" and result["target"] == target, result
        pm("accept", run)
        checks.append({k:result[k] for k in ("target", "status", "source_sha256", "loaded")})

    def lexical(query=HELPER):
        hits = find(query, "--origin", "generated")
        last = [e for e in lines(timeline) if e["event_type"] == "retrieved"][-1]
        assert [h["name"] for h in last["hits"]] == [h["name"] for h in hits]
        stats = last.get("retirement")
        if policy == "K0":
            assert stats is None
        else:
            assert stats["policy"] == policy and stats["fallback"] is None and stats["eligible"] == 1, stats
        return dict(names=[h["name"] for h in hits], retirement=stats)

    Path("aux").write_text(f'lemma {HELPER}: "{GOAL}" by simp\n')
    check("c0001", "by simp", "--aux", "aux")
    provider = json.loads(selection.read_bytes())["c0001"]
    before = lexical()
    assert HELPER in before["names"], before
    check("c0002", "by simp")
    snapshot = selection.read_bytes()
    weak = lexical("")
    after = lexical()
    assert (HELPER in weak["names"]) == (policy == "K0") and weak["names"] == lexical("")["names"], weak
    assert (HELPER in after["names"]) == (policy != "K2"), after
    if policy != "K0":
        stats = after["retirement"]
        assert stats["dormant"] == 1 and stats["reactivated"] == int(policy == "K4"), stats
    exact, base = find("--fact", HELPER, "--fact", "TrueI")["results"]
    assert exact["status"] == "requires_import" and exact["providers"][0]["id"] == "c0001", exact
    assert base["status"] == "indexed", base

    with subprocess.Popen(["./pm", "probe-server"]) as server:
        log = Path("state/probe/server.log")
        for _ in range(160):
            if log.exists() and "PROBE_READY" in log.read_text(errors="replace"):
                break
            if server.poll() is not None:
                raise RuntimeError(log.read_text()[-1000:])
            time.sleep(1)
        else:
            server.terminate()
            raise TimeoutError("probe-server")
        try:
            observation = scoped()
        finally:
            Path("state/probe/stop").touch()
            assert server.wait(timeout=30) == 0
    post_probe = lexical("")
    assert (HELPER in post_probe["names"]) == (policy != "K2"), post_probe
    assert snapshot == selection.read_bytes()
    check("c0003", PROOF, *DEP)
    selected = json.loads(selection.read_bytes())
    assert selected["c0001"] == provider and selected["c0003"]["imports"] == ["c0001"]
    assert selected["c0003"]["proof"] == PROOF and "c0001" in checks[-1]["loaded"]
    pm("build")
    audit = audit_timeline(list(lines(timeline)), selected, "local")
    assert not any(audit[k] for k in ("issues","unfinished","open_slots","unidentified")), audit
    assert audit["selection_commits"] == audit["compatible_best"] == 3, audit
    return dict(policy=policy, seed=seed, checks=checks, before=before, after=after,
                target_only=weak, target_only_after_probe=post_probe, exact=exact["status"], base=base["status"], probe=observation, audit=audit)


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from regen.v5.__main__ import prepare
    from regen.v5.offline_reuse.native import IMAGE
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("assets", type=Path)
    cli.add_argument("seed", type=Path)
    cli.add_argument("--policies", choices=("K0","K2","K4"), nargs="+", default=["K0","K2","K4"])
    cli.add_argument("--jobs", type=int, choices=(1,2), default=1)
    args = cli.parse_args()
    a = args.assets
    with tempfile.TemporaryDirectory() as tmp:
        source, stage = Path(tmp)/"source.json", Path(tmp)/"stage"
        contracts = [dict(id=f"c{i:04d}", name=f"trial_{i}", context=["context begin interpretation Arch ."],
                          statement=f'lemma trial_{i}: "{prop}"')
                     for i, prop in enumerate(("True", "False = False", GOAL), 1)]
        source.write_text(json.dumps(dict(contracts=contracts)))
        prepare(source, stage)
        cmd = ["docker","run","--rm","--pull=never","--network","none","--cpus","3",
               "--memory","14g","--memory-swap","14g","--pids-limit","512","-e",f"PM_IMAGE_DIGEST={IMAGE}"]
        for src, dst in [(stage,"/stage"),(Path(__file__),"/trial.py"),(args.seed,"/foundation-cache"),
                         (a/"isabelle","/workspace/verification/isabelle"),(a/"l4v","/sel4-project/verification/l4v"),
                         (a/"semantic-base","/semantic-base"),(a/"heaps","/parent-heaps")]:
            cmd += ["-v", f"{src.resolve(strict=True)}:{dst}:ro"]
        def run(policy):
            env = [] if policy == "K0" else ["-e",f"PM_RETIREMENT={policy}"]
            result = subprocess.check_output(cmd + env + [IMAGE,"bash","-ec",SHELL])
            print(policy, "passed", file=sys.stderr)
            return json.loads(result)

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            runs = list(pool.map(run, args.policies))
        print(json.dumps(dict(image=IMAGE, stage_sha256=hashlib.sha256((stage/"manifest.json").read_bytes()).hexdigest(),
                              contracts=contracts, runs=runs), indent=2))


if __name__ == "__main__":
    if sys.argv[1:] == ["--inside"]:
        print(json.dumps(trial()))
    else:
        main()
