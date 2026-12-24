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
./pm probe c0002 proof --prefix prefix --warm-prefix
./pm probe c0002 proof --prefix prefix
echo 'lemma pm_local: "True" by (rule pm_shared)' > aux
echo 'by (rule pm_local)' > local-proof
./pm probe c0002 local-proof --prefix prefix --aux aux
echo 'apply (rule pm_local) done' > local-proof
./pm probe c0002 local-proof --prefix prefix --aux aux
echo 'lemma pm_local: "True" by simp' > aux
./pm probe c0002 local-proof --prefix prefix --aux aux
# Leave the goal open and require a visible state.
echo '' > partial
if ./pm probe c0002 partial --prefix prefix --aux aux > partial.log; then exit 1; fi
grep -q 'True' partial.log
echo 'lemma pm_shared: "True" by auto' > prefix
./pm probe c0002 local-proof --prefix prefix --aux aux
python3 - <<'ASSERT'
import json
rows = [json.loads(l) for l in open("state/probe/probes.jsonl")]
assert rows[1]["warm_prefix"] and rows[1]["body_started"] and rows[1]["prefix_seconds"] >= 0
assert rows[3]["resumed_segments"] == 1 and not rows[3]["warm_prefix"]
done = [x for x in rows if x["aux_segment"] and x["status"] != "running"]
assert [x["aux_hit"] for x in done] == [False, True, False, True, False], done
assert done[1]["resumed_segments"] == 2 and done[1]["stored_segments"] == 0
assert done[2]["resumed_segments"] == 1 and done[2]["stored_segments"] == 1
assert done[3]["status"] == "partial" and not any(x["publishable"] for x in rows)
ASSERT
echo 'lemma branch_only: "True" by (rule pm_shared)' > branch
./pm probe --raw --target c0002 --purpose helper --prefix prefix < branch
if echo 'thm branch_only' | ./pm probe --raw --target c0002 --purpose query --prefix prefix; then exit 1; fi
./pm probe-server --long &
slow=$!
for i in $(seq 1 160); do
  grep -qs PROBE_READY state/probe-long/server.log && break
  kill -0 "$slow" || exit 1
  sleep 1
done
grep -q PROBE_READY state/probe-long/server.log
./pm probe --long c0002 proof --prefix prefix
grep -q '"status": "finished"' state/probe-long/probes.jsonl
touch state/probe-long/stop
wait "$slow"
touch state/probe/stop
wait "$pid"
test ! -e state/refine/selected.json
echo '{"c0001":{"proof":"by simp","aux":"lemma pm_shared: \"True\" by simp","imports":[]}}' > job
./pm submit job
./pm worker --once --floor-gib 0
./pm poll
./pm serve > service.log &
resident=$!
for i in $(seq 1 160); do
  test -f state/refine/service.json && break
  kill -0 "$resident" || exit 1
  sleep 1
done
echo 'lemma pm_lib: "True" by simp' >helper
./pm library helper --arch >lib.json
echo 'by (rule pm_lib)' >use-lib
./pm check c0002 use-lib --dep c0001 --library lib.json --resident
./pm check c0002 use-lib --dep c0001 --library lib.json --auto | tee result
# A stale resident consumer must not survive a bad replacement. A successful
# sibling can be selected idempotently without replacing anything.
echo '{"c0001":{"proof":"by simp","aux":"lemma pm_shared: \"True\" by simp","imports":[]},"c0002":{"proof":"by (rule missing_demo_fact)","aux":"","imports":[]}}' > mixed
mixed_job=$(./pm submit mixed --partial --resident)
./pm worker --once --floor-gib 0
./pm poll "$mixed_job" > mixed.json
python3 - <<'ASSERT'
import json
job, = json.load(open("mixed.json"))
assert job["state"]=="partial" and job["verified"]==["c0001"] and job["unverified"]==["c0002"], job
assert list(json.load(open("state/refine/selected.json")))==["c0001"]
ASSERT
touch "$(head -1 service.log)/stop"
wait "$resident"
./pm accept "$(awk 'NR==1 {print $1}' result)"
./pm build
./pm status
test -f state/refine/built/Goal_c0002.thy
test -f state/refine/built/Library_*.thy
PYTHONPATH=/src/tooling python3 -B - <<'AUDIT'
from pathlib import Path
import json
from vero.isabelle.campaign_log import audit_timeline, lines
events=list(lines(Path("state/timeline.jsonl")))
summary=audit_timeline(events,json.load(open("state/refine/selected.json")),"local")
print(summary)
assert not summary["issues"] and not summary["unfinished"] and not summary["open_slots"]
assert summary["selection_commits"]==2 and 1<=summary["peak_slots"]<=4
assert summary["compatible_best"]==summary["historical_best"]==2
assert len(summary["plan_hashes"])==1 and not summary["unidentified"]
assert summary["counts"]["resident_started"]==3
assert summary["counts"]["build_published"]==1
assert any(x.get("aux_hit") for x in events)
AUDIT
SCRIPT
