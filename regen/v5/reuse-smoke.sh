#!/bin/bash
# Exercise the staged commands, real Probe and formal check inside one disposable container.
set -euo pipefail
assets=$(realpath "$1")
cd "$(dirname "$0")/../.."
python3 -B - "$assets" <<'PY'
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from regen.v5.__main__ import prepare

assets = Path(sys.argv[1])
with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    benchmark = root/"contracts.json"
    stage = root/"stage"
    rows = [dict(id=f"c{i:04d}",name=f"demo_{i}",context=["context begin interpretation Arch ."],
                 statement=f'lemma demo_{i}: "(n::nat) = n"') for i in (1,2)]
    benchmark.write_text(json.dumps(dict(contracts=rows)))
    prepare(benchmark, stage)
    args = ["docker","run","--rm","--network","none","--pull=never","--cpus","3",
            "--memory","14g","--memory-swap","14g"]
    for path,dest in [(stage,"/stage"),(assets/"isabelle","/workspace/verification/isabelle"),
                      (assets/"l4v","/sel4-project/verification/l4v"),
                      (assets/"semantic-base","/semantic-base"),(assets/"heaps","/parent-heaps")]:
        args.extend(["-v",f"{path.resolve(strict=True)}:{dest}:ro"])
    subprocess.run(args+["sel4-public:tuned","bash","-ec",r'''
set -o pipefail
cp -r /stage/work /work
cp -r /stage/task /task
cd /work
mkdir -p /run/native-gate /agent-home/.isabelle/etc
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_AGENT=main PM_ATTEMPT=smoke PM_MAX_AGENTS=2
./pm plan main >/dev/null
./pm join peer >/dev/null
echo 'lemma reusable_eq: "(n::nat) = n" by simp' > draft
echo 'lemma trial: "(n::nat) = n"' > claim
./pm assist create c0001 peer "$(cat claim)" > created.json
id=$(python3 -c 'import json; print(json.load(open("created.json"))["id"])')
./pm probe-server &
pid=$!
for i in $(seq 1 160); do
    grep -qs PROBE_READY state/probe/server.log && break
    kill -0 "$pid" || { tail -30 state/probe/server.log; exit 1; }
    sleep 1
done
grep -q PROBE_READY state/probe/server.log
PM_AGENT=peer ./pm handoff peer --target c0001 > assigned.json
PM_AGENT=peer ./pm probe --raw --purpose helper --target c0001 < draft > proof.log
probe=$(awk 'NR==1 {print $1}' proof.log)
PM_AGENT=peer ./pm assist complete "$id" draft --probe "$probe" > delivery.json
./pm assist integrate "$id" "Reuse in the provider aux" > integrated.json
touch state/probe/stop
wait "$pid"
test ! -e state/refine/selected.json
python3 - <<'TEST'
import json
from pathlib import Path
assert json.load(open("assigned.json"))["assists"][0]["status"]=="assigned"
delivery = json.load(open("delivery.json"))
assert delivery["probe"]["status"]=="finished" and delivery["probe"]["publishable"] is False
assert json.load(open("integrated.json"))["status"]=="integrated"
item = dict(aux=Path("draft").read_text(),proof="by (rule reusable_eq)",imports=[])
json.dump({"c0001":item, "c0002":dict(item,aux="",imports=["c0001"])},open("batch","w"))
TEST
./pm check-batch batch | tee result
./pm accept "$(awk 'NR==1 {print $1}' result)"
./pm find reusable_eq --statement claim --dep c0001 --examples 2 > hits.json
PYTHONPATH=/stage/tooling python3 -B - <<'TEST'
import json
from pathlib import Path
from vero.isabelle.campaign_log import audit_timeline, lines
hit = json.load(open("hits.json"))[0]
assert hit["scope"]=="direct" and hit["statement_match"]=="same_tokens", hit
assert hit["name"]=="reusable_eq" and hit["examples"][0]["consumer"]=="c0002", hit
selection = json.load(open("state/refine/selected.json"))
assert set(selection)=={"c0001","c0002"}
summary = audit_timeline(list(lines(Path("state/timeline.jsonl"))),selection,"local")
assert not summary["issues"] and not summary["unfinished"], summary
print("PASS: helper Probe, handoff, formal acceptance, statement, examples and audit")
TEST
'''],check=True)
PY
