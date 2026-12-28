#!/bin/bash
# Tests proof branches in a disposable Semantic_Base process. Optional second
# argument: the warm-002 run directory. Only the eight listed inputs are mounted.
set -euo pipefail
assets=$(realpath "$1")
samples=$(mktemp -d)
trap 'rm -f "$samples"/{a,b,c,d,e,f,g,h}; rmdir "$samples"' EXIT
mode=smoke
if [[ $# -eq 3 ]]; then
    [[ "$3" = on || "$3" = off ]]
    mode=$3
    rmdir "$samples"
    trap - EXIT
    samples=$(realpath "$2")
elif [[ $# -gt 1 ]]; then
    copy_input() { cp "$2"/work/state/probe*/"$3"/input "$samples/$1"; }
    copy_input g "$2" bfb7d6cf1f734241a028067e2ca186f1
    copy_input h "$2" 15545977e33347dcae78208367b745e7
    copy_input a "$2" c32defcbdf8c4350981817ae02a8e7a8
    copy_input b "$2" 84393d15b80548939f1c9a324fb5708d
    copy_input c "$2" 9a29158e00e04b959d3cbac34cce5b89
    copy_input d "$2" 07473d17baab4cc1b790ace5b860eb22
    copy_input e "$2" eaccb1c2588848c791b03690eb7d79e1
    copy_input f "$2" 1e61c52ecf254f16a299a67d1b4b6898
fi
# Optional production predictor tests. Avoid a full Arch export for cache-only tests.
prediction=()
if [[ ${PM_TEST_PREDICTION:-0} == 1 ]]; then
    prediction=(-e PM_TEST_PREDICTION=1 -e "PM_IMAGE_DIGEST=$(docker image inspect sel4-public:tuned --format '{{.Id}}')")
    if [[ -n ${PM_TEST_FOUNDATION_CACHE:-} ]]; then
        prediction+=(-v "$(realpath -e "$PM_TEST_FOUNDATION_CACHE"):/foundation-cache:ro")
    fi
fi
cd "$(dirname "$0")"
docker run -i --rm --pull=never -e STEP_MODE="$mode" --network none --cpus 3 --memory 12g --memory-swap 12g \
  "${prediction[@]}" -v "$PWD:/src:ro" -v "$samples:/samples:ro" \
  -v "$(realpath "$assets/isabelle"):/workspace/verification/isabelle:ro" \
  -v "$(realpath "$assets/l4v"):/sel4-project/verification/l4v:ro" \
  -v "$(realpath "$assets/semantic-base"):/semantic-base:ro" \
  -v "$(realpath "$assets/heaps"):/parent-heaps:ro" sel4-public:tuned bash -se <<'SCRIPT'
mkdir -p /work /task /run/native-gate /agent-home/.isabelle/etc
cp /src/work/{*.py,probe,probe-server,pm,probe.ML,export_facts.ML} /work/
cp -r /src/task/bin /task/
cd /work
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /src/task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_AGENT=step-test
cat >/task/benchmark.json <<'JSON'
{"benchmark_id":"smoke","base_import":"Semantic_Base.Semantic_Root","contracts":[
{"id":"c0001","name":"pm_test","context":["context begin interpretation Arch ."],"statement":"lemma pm_test: \"True \\<and> True\""}]}
JSON
if [[ $STEP_MODE == smoke && ${PM_TEST_PREDICTION:-0} == 1 ]]; then
  HOME=/agent-home USER_HOME=/agent-home python3 prepare_facts.py
fi
./pm probe-server &
pid=$!
trap 'touch state/probe/stop; wait "$pid" || true' EXIT
for i in $(seq 1 160); do
  grep -qs PROBE_READY state/probe/server.log && break
  kill -0 "$pid" || { tail -30 state/probe/server.log; exit 1; }
  sleep 1
done
grep -q PROBE_READY state/probe/server.log
if [[ $STEP_MODE == smoke ]]; then
  python3 -u /src/step_cache_cases.py
  python3 -u /src/test_probe_feedback.py --native
  python3 -u /src/test_live_facts.py --native
  python3 -u /src/test_proof_library.py --native
  if [[ ${PM_TEST_PREDICTION:-0} == 1 ]]; then
    python3 -u /src/test_prediction_cli.py --native
  fi
else
  python3 -u /src/step_benchmark.py --lane "$STEP_MODE"
fi
test ! -e state/refine/selected.json
SCRIPT
