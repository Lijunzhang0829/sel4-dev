"""Measure adjacent archived proof edits with Isabelle's lexer; never execute proofs."""
import argparse
import json
import statistics
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

ML = r"""
let
  val keywords = Thy_Header.get_keywords (Thy_Info.get_theory "Semantic_Base.Semantic_Root")
  fun spans file =
    Symbol_Pos.explode (File.read (Path.explode file), Position.file "input")
    |> Token.tokenize keywords {strict = false}
    |> Outer_Syntax.parse_spans |> map Command_Span.content
  fun common (x::xs) (y::ys) n =
        if map Token.source_of x = map Token.source_of y then
          common xs ys (if exists Token.is_proper x then n+1 else n)
        else n
    | common _ _ n = n
  fun examine line =
    let val [a,b] = space_explode " " line
        val x = spans a and y = spans b
        val count = length (filter (exists Token.is_proper) y)
    in writeln ("OVERLAP " ^ Int.toString (common x y 0) ^ " " ^ Int.toString count) end
in List.app examine (File.read_lines (Path.explode "pairs")) end
"""


def measure(assets, run, tmp):
    config = json.loads((run / "log/result.json").read_bytes())
    start, resume, end = [datetime.fromisoformat(config[k]).timestamp()
                          for k in ("original_started_at", "started_at", "finished_at")]
    last, pairs = {}, []
    with (run / "log/timeline.jsonl").open() as f:
        for i, e in enumerate(map(json.loads, f)):
            if e["event_type"] != "probe_finished" or e.get("probe_purpose") != "proof":
                continue
            t = e["utc_ns"] / 1e9
            if not (start <= t <= start + config["consumed_seconds"] or resume <= t <= end):
                continue
            if not e.get("body_started") or e.get("agent_id") == "reconstruction":
                continue
            key = (e["logical_target"], e["checker_id"], e["context_hash"])
            path = run / "work/state" / e["lane"] / e["probe_id"] / "input"
            if not path.resolve().is_relative_to((run / "work/state").resolve()):
                raise ValueError("Invalid archive path")
            body = path.read_bytes()[34:].split(b"\x01")[-1]
            name = str(i)
            (tmp / name).write_bytes(body)
            if key in last and last[key][1] != body:
                pairs.append(last[key][0] + " " + name)
            last[key] = name, body
    (tmp / "pairs").write_text("\n".join(pairs) + "\n")
    args = ["docker", "run", "--rm", "--network", "none", "--cpus", "3", "--memory", "12g"]
    for asset, dest in [("isabelle", "/workspace/verification/isabelle"),
                        ("semantic-base", "/semantic-base"), ("l4v", "/sel4-project/verification/l4v"),
                        ("heaps", "/parent-heaps")]:
        args.extend(["-v", f"{(assets / asset).resolve()}:{dest}:ro"])
    launch = Path(__file__).with_name("task") / "launch.sh"
    args.extend(["-v", f"{launch.resolve()}:/launch.sh:ro", "-v", f"{tmp}:/samples:ro",
                 "-w", "/samples", "sel4-public:tuned", "bash", "-ec", """
export HOME=/tmp/test USER_HOME=/tmp/test L4V_ARCH=ARM
mkdir -p "$HOME/.isabelle/etc"
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /launch.sh > "$HOME/.isabelle/etc/settings"
/workspace/verification/isabelle/bin/isabelle process -d /sel4-project/verification/l4v -d /semantic-base -l Semantic_Base -e "$1"
""", "overlap", ML])
    result = subprocess.run(args, stdout=subprocess.PIPE, text=True, timeout=300)
    rows = [list(map(int, line.split()[1:])) for line in result.stdout.splitlines()
            if line.startswith("OVERLAP ")]
    if result.returncode or len(rows) != len(pairs):
        raise RuntimeError(result.stdout[-700:])
    print(dict(edits=len(rows), with_two_or_more=sum(n >= 2 for n, _ in rows),
               median_common=statistics.median(n for n, _ in rows),
               shared_commands=sum(n for n, _ in rows), total_commands=sum(m for _, m in rows)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("assets", type=Path)
    parser.add_argument("warm_run", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        measure(args.assets, args.warm_run, Path(tmp))
