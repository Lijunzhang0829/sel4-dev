"""Run inside the isolated step-cache-smoke.sh container."""
import json
import os
from pathlib import Path
import subprocess


def check(body, *args, expected, raw=False, hit=None):
    cmd = ["./pm", "probe", *args, *(["--raw"] if raw else ["c0001"])]
    p = subprocess.run(cmd, input=body, text=True, capture_output=True, timeout=180)
    log = Path("state/probe/probes.jsonl")
    assert log.exists(), p
    row = json.loads(log.read_text().splitlines()[-1])
    assert row["status"] == expected and p.returncode == int(expected != "finished"), (p, row)
    assert not row["publishable"] and "PROBE_STEP " not in p.stdout
    if hit is not None:
        assert row.get("commands_resumed") == hit, (row, p.stdout)
    lines = [line for line in p.stdout.splitlines()[1:] if not line.startswith("PROBE_")]
    lines += [line for line in p.stdout.splitlines() if line.startswith("PROBE_ERROR ")]
    return row, lines


prefix = "apply (rule conjI)\napply (rule TrueI)\n"
bad = prefix + "apply (rule missing_fact)"
ok = prefix + "apply (rule TrueI) done"
_, err = check(bad, expected="error", hit=0)
assert check(bad, "--no-step-cache", expected="error")[1] == err
check(ok, expected="finished", hit=3)
_, goals = check(prefix, expected="partial", hit=2)
assert goals and check(prefix, "--no-step-cache", expected="partial")[1] == goals
check("apply (rule impI) done", expected="error", hit=0)
check(prefix + "apply (rule FalseE) done", expected="error", hit=3)
check(ok, expected="finished", hit=4)
Path("aux").write_text('lemma extra: "True" by simp')
check(bad, "--aux", "aux", "--warm-prefix", expected="error", hit=0)
check(ok, "--aux", "aux", expected="finished", hit=3)
Path("aux").write_text('lemma extra: "True" by auto')
check(ok, "--aux", "aux", expected="finished", hit=0)
raw = 'lemma other: "True \\<and> True"\n' + ok
row, _ = check(raw, expected="finished", raw=True)
assert not row["step_cache"] and "commands_resumed" not in row
check(raw, "--step-cache", expected="finished", raw=True, hit=0)
check(raw, "--step-cache", "--base", expected="finished", raw=True, hit=0)
check(raw, "--step-cache", expected="finished", raw=True, hit=4)
# Never replay diagnostic commands from a cache. Span boundaries must also
# respect nested comments, and a changed statement must start from scratch.
diag = 'lemma diag: "True"\nthm TrueI\napply (rule TrueI) done'
for _ in range(2):
    row, lines = check(diag, "--step-cache", raw=True, expected="finished", hit=0)
    assert row["commands_barrier"] == 2 and lines
comment = "(* outer (* apply done *) *) " + ok
check(comment, expected="finished", hit=0)
check(comment, expected="finished", hit=4)
os.environ["PM_STEP_CACHE"] = "0"
disabled, _ = check(ok, expected="finished")
assert not disabled["step_cache"] and "commands_resumed" not in disabled
check(comment, "--step-cache", expected="finished", hit=4)
del os.environ["PM_STEP_CACHE"]
# Embedded ML can produce messages or depend on external state. Re-run it.
dynamic = r'''lemma dyn: "True"
apply (tactic \<open>resolve_tac @{context} [@{thm TrueI}] 1\<close>)
done'''
for _ in range(2):
    row, _ = check(dynamic, "--step-cache", raw=True, expected="finished", hit=0)
    assert row["commands_barrier"] == 2 and row["commands_stored"] == 0
# Fill the segment cache with 128 distinct nested keys. The old owner
# must lose its checkpoints even when all other bodies bypass the cache.
Path("segment").write_text("(* unique branch *)")
check(ok, "--prefix", "segment", expected="finished", hit=0)
row, _ = check(ok, "--prefix", "segment", expected="finished", hit=4)
before_entries = row["commands_entries"]
Path("pad").write_text("(* pad *)")
check(ok, *(["--prefix","pad"]*128), "--no-step-cache", expected="finished")
row, _ = check(diag, "--step-cache", raw=True, expected="finished", hit=0)
assert row["commands_entries"] < before_entries
check(bad, "--prefix", "segment", expected="error", hit=0)
row, _ = check("(*" + "x"*131073 + "*)" + ok, expected="finished")
assert "commands_total" not in row and not row["commands_stored"]
print("barrier / eviction / large body passed")
print("branch tests passed")
for target, first, second in [("c0030","a","b"), ("c0001","c","d"), ("c0149","e","f")]:
    if not Path("/samples/a").exists():
        break
    before, after = [Path("/samples", key).read_text() for key in (first, second)]
    assert before[33] == after[33] and chr(1) not in before + after
    opts = ["--long"] + (["--base"] if before[33] == "0" else [])
    initial, _ = check(before[34:], *opts, "--step-cache", raw=True, expected="error")
    full, ref = check(after[34:], *opts, "--no-step-cache", raw=True, expected="finished")
    cached, observed = check(after[34:], *opts, "--step-cache", raw=True, expected="finished")
    print(target, "barrier", initial.get("commands_barrier"), "resumed", cached["commands_resumed"], "/", cached["commands_total"],
          "seconds off/on", round(full["seconds"], 3), round(cached["seconds"], 3))
    assert ref == observed, (ref[:3], observed[:3])
    assert cached["commands_resumed"] >= (300 if target == "c0149" else 1)

if Path("/samples/g").exists():
    old, new = [Path("/samples", key).read_text() for key in ("g", "h")]
    assert old[33] == new[33] == "1"
    pre, old_body = old[34:].split(chr(1))
    same, new_body = new[34:].split(chr(1))
    assert pre == same and pre.endswith("\n")
    Path("shared").write_text(pre[:-1])
    opts = ["--prefix", "shared"]
    check(old_body, *opts, "--step-cache", raw=True, expected="error")
    _, full = check(new_body, *opts, "--no-step-cache", raw=True, expected="finished")
    row, cached = check(new_body, *opts, "--step-cache", raw=True, expected="finished")
    assert full == cached and any("Ignoring duplicate rewrite rule" in line for line in full)
    assert row["commands_output"] == 1
    print("c0154 warning preserved", row["commands_resumed"], "/", row["commands_total"])
