#!/bin/bash
# Use a fresh independent state, recheck combined modules, require kernel replay.
set -euo pipefail
sha256sum -c --quiet freeze.sha256
r=$PWD/runs/${1:?pilot id}
sha256sum -c --quiet "$r/log/binding"
export PM_WORK=$(mktemp -d "$r/audit.XXXXXXXX")
cp "$r"/work/state/*/selected.json "$PM_WORK/input.json"
echo "$PM_WORK"
bash run.sh <<'AUDIT'
./pm check-batch input.json >receipt
./pm accept "$(cut -d' ' -f1 receipt)"
./pm build
./pm export >output.json
./pm generate >modules.v.txt
python3 - <<'PY'
import json
s=json.load(open("output.json"))
assert s and s==json.load(open("input.json"))
print("KERNEL_REPLAY_OK",len(s),sorted(s))
PY
AUDIT
sha256sum "$PM_WORK"/{input.json,output.json,modules.v.txt}
source run.sh
docker run --rm "${opts[@]}" -v "$PWD/assumptions.py:/assumptions.py:ro" \
    "$image" python3 -I -B /assumptions.py >"$PM_WORK/assumptions.log" 2>&1
echo "ASSUMPTIONS_RECORDED $PM_WORK/assumptions.log"
