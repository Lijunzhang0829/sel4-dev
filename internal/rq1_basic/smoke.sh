#!/bin/bash
# Runs only inside a disposable verifier.
set -euo pipefail
cp -r /seed /work
cd /work
mkdir -p /run/native-gate /agent-home/.isabelle/etc
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_NATIVE_SLOTS=2
trap 'echo "failure at $LINENO"; tail -20 state/probe/server.log || :; find state/refine -name diagnostic.log -exec tail -8 {} \; |tail -40' ERR
case "$DATASET" in
  cisc) id=t0052; proof='by (cases x) simp_all'; other=t0042 ;;
  echronos) id=t0072; proof='by auto'; other=t0001 ;;
  *) id=c9990; proof='by simp'; other=c0001 ;;
esac
./pm list >list
wc -l list
./pm show "$id"
./pm generate --full
./pm resources
./pm probe-server &
pid=$!
for i in $(seq 1 240); do
    grep -qs PROBE_READY state/probe/server.log && break
    kill -0 "$pid"
    sleep 1
done
grep -q PROBE_READY state/probe/server.log
echo "$proof" > proof
echo 'by (rule missing_rq1_fact)' >wrong
./pm probe "$id" proof
./pm probe "$id" proof --no-step-cache
./pm probe "$other" --raw < <(printf 'term True\n')
if ./pm probe "$other" - <<< 'apply -' >open-goal; then exit 1; fi
grep ' partial ' open-goal
if ./pm probe "$id" wrong; then exit 1; fi
./pm stop probe
wait "$pid"
./pm serve --lane 2 >resident.log &
pid=$!
for i in $(seq 1 240); do
    test -s state/refine/service-2.json && break
    kill -0 "$pid"
    sleep 1
done
./pm resources
if ./pm check "$id" wrong --resident --lane 2; then exit 1; fi
./pm check "$id" proof --resident --lane 2 | tee first
./pm accept "$(awk 'NR==1{print $1}' first)"
case "$DATASET" in
  cisc) next=t0053; body='by (cases x) simp_all' ;;
  echronos) next=t0051; body='by simp' ;;
  *) next=c9991; body='by (rule fixture0)' ;;
esac
printf '{"%s":{"aux":"","proof":"%s","imports":["%s"]}}' "$next" "$body" "$id" >batch.json
./pm check-batch batch.json --resident --lane 2 | tee second
./pm accept "$(awk 'NR==1{print $1}' second)"
./pm stop resident --lane 2
wait "$pid"
./pm check "$id"
./pm status
./pm build
test -L state/refine/built
echo "PASS $DATASET"
