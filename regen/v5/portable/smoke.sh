#!/bin/bash
# Pipe into portable/run.sh for the bundled Lean std task or CISC.
set -euo pipefail
case "$(cat /method/checker)" in
    lean) goal=map; proof=Std.DHashMap.isEmpty_empty ;;
    cisc) goal=t0052; proof='by (cases x) simp_all' ;;
    *) echo 'Expected lean (std) or cisc' >&2; exit 2 ;;
esac
pm plan main helper
pm brief main
pm handoff helper
pm tasks >files/before
printf '%s\n' "$proof" >files/proposal
pm check "$goal" files/proposal >files/receipt
pm tasks >files/checked
cmp files/before files/checked
./pm accept "$(awk 'NR==1 {print $1}' files/receipt)"
pm tasks >files/after
pm show "$goal" --statement >files/statement
pm find "$(cat files/statement)" --receipt --limit 50 >files/hits
python3 - "$goal" <<'PY'
import json
from pathlib import Path
import sys

goal = sys.argv[1]
def read(name):
    return json.loads((Path("files") / name).read_bytes())

assert {r["id"] for r in read("before")} - {r["id"] for r in read("after")} == {goal}
assert any(h["id"] == goal and h["state"] == "selected" for h in read("hits")["result"])
print("Selection visible in tasks and find", goal)
PY
