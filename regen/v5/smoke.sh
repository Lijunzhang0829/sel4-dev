#!/bin/bash
set -euo pipefail
assets=$(realpath "$1")
cd "$(dirname "$0")"
docker run -i --rm --network none --cpus 3 --memory 12g \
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
cat >/task/benchmark.json <<'JSON'
{"benchmark_id":"smoke","base_import":"Semantic_Base.Semantic_Root","contracts":[
{"id":"c0001","name":"pm_provider","context":["context begin interpretation Arch ."],"statement":"lemma pm_provider: \"True\""},
{"id":"c0002","name":"pm_consumer","context":["context begin interpretation Arch ."],"statement":"lemma pm_consumer: \"True\""}]}
JSON
./pm plan producer consumer
./pm probe-server &
pid=$!
for i in $(seq 1 160); do
  grep -qs PROBE_READY state/probe/server.log && break
  kill -0 "$pid" || { tail -30 state/probe/server.log; exit 1; }
  sleep 1
done
grep -q PROBE_READY state/probe/server.log
echo 'lemma pm_shared: "True" by simp' > prefix
echo 'by (rule pm_shared)' > proof
./pm probe c0002 proof --prefix prefix
./pm probe c0002 proof --prefix prefix
touch state/probe/stop
wait "$pid"
test ! -e state/refine/selected.json
echo '{"c0001":{"proof":"by simp","aux":"lemma pm_shared: \"True\" by simp","imports":[]}}' > job
./pm submit job
./pm worker --once --floor-gib 0
./pm poll
./pm check c0002 proof --dep c0001 | tee result
./pm accept "$(awk 'NR==1 {print $1}' result)"
./pm build
./pm status
test -f state/refine/built/Goal_c0002.thy
SCRIPT
