#!/bin/bash
set -euo pipefail
assets=$(realpath "$1")
cd "$(dirname "$0")/../../.."
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
cat >"$scratch/input.json" <<'JSON'
{"contracts":[
{"id":"c0001","name":"example_provider","context":[],"statement":"lemma example_provider: \"True\""},
{"id":"c0002","name":"example_consumer","context":[],"statement":"lemma example_consumer: \"True\""}]}
JSON
python3 -B -m regen.v5.base "$scratch/input.json" "$scratch/stage"
docker run --rm -i --network none --cpus 3 --memory 24g \
  -v "$scratch/stage/work:/seed:ro" -v "$scratch/stage/task:/task:ro" \
  -v "$(realpath "$assets/isabelle"):/workspace/verification/isabelle:ro" \
  -v "$(realpath "$assets/l4v"):/sel4-project/verification/l4v:ro" \
  -v "$(realpath "$assets/semantic-base"):/semantic-base:ro" \
  -v "$assets/heaps:/parent-heaps:ro" sel4-public:tuned bash -se <<'CONTAINER'
set -o pipefail
cp -r /seed /work
cd /work
mkdir -p /run/native-gate /agent-home/.isabelle/etc
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_NATIVE_SLOTS=2
./pm probe-server &
pid=$!
for i in $(seq 1 160); do
    grep -qs PROBE_READY state/probe/server.log && break
    kill -0 "$pid" || { tail -30 state/probe/server.log; exit 1; }
    sleep 1
done
grep -q PROBE_READY state/probe/server.log
echo 'by simp' > proof
./pm probe c0001 proof
touch state/probe/stop
wait "$pid"
./pm check c0001 proof | tee first
./pm accept "$(awk 'NR==1{print $1}' first)"
echo 'by (rule example_provider)' > proof
./pm check c0002 proof --dep c0001 | tee second
./pm accept "$(awk 'NR==1{print $1}' second)"
./pm status | grep '2 checked, 2 selected, 2 total'
./pm build
test -L state/refine/built
CONTAINER
