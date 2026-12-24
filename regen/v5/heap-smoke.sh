#!/bin/bash
set -euo pipefail
assets=$(realpath "$1")
cd "$(dirname "$0")"
docker run -i --rm --network none --cpus 3 --memory 24g \
  -v "$PWD:/src:ro" -v "$(realpath "$assets/isabelle"):/workspace/verification/isabelle:ro" \
  -v "$(realpath "$assets/l4v"):/sel4-project/verification/l4v:ro" \
  -v "$(realpath "$assets/semantic-base"):/semantic-base:ro" \
  -v "$assets/heaps:/parent-heaps:ro" sel4-public:tuned bash -se <<'SCRIPT'
cp -r /src/work /work
cp -r /src/task /task
cd /work
mkdir -p /run/native-gate /agent-home/.isabelle/etc
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM
export PM_AGENT=smoke PM_ATTEMPT=smoke-1
cat >/task/benchmark.json <<'JSON'
{"benchmark_id":"smoke","base_import":"Semantic_Base.Semantic_Root","contracts":[
{"id":"c0001","name":"pm_provider","context":["context begin interpretation Arch ."],"statement":"lemma pm_provider: \"True\""},
{"id":"c0002","name":"pm_consumer","context":["context begin interpretation Arch ."],"statement":"lemma pm_consumer: \"True\""}]}
JSON
./pm plan producer consumer
export PM_NATIVE_SLOTS=1
echo 'by simp' >proof
./pm check c0001 proof | tee source
./pm accept "$(head -c32 source)"
./pm checkpoint c0001 --expected-reuse 3 | tee saved
snap=$(head -c32 saved)
./pm serve --checkpoint "$snap" >service.log &
pid=$!
for i in $(seq 1 160); do
    [ ! -f state/refine/service.json ] || break
    kill -0 "$pid" || exit 1
    sleep 1
done
trap 'tail -30 state/refine/services/*/diagnostic.log' ERR
echo 'by (rule pm_provider)' >use
./pm check c0002 use --dep c0001 --resident --timeout 240 | tee result
touch "$(head -1 service.log)/stop"
wait "$pid"
./pm accept "$(head -c32 result)"
python3 - <<'PY'
import json
r=json.load(open('state/refine/runs/'+open('result').read(32)+'/result.json'))
print('loading',r['loaded'])
assert r['loaded']==['c0002']
assert r['heap_reused']==['c0001']
saved='state/refine/runs/'+open('saved').read(32)
assert json.load(open(saved+'/heap-stats.json'))['hits']==1
print('heap bytes',json.load(open(saved+'/result.json'))['heap_bytes'])
PY
SCRIPT
