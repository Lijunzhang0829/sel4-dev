# Feed into run.sh DATASET STAGE cli on a clean production stage.
set -euo pipefail
./pm list | wc -l
case "$DATASET" in
  refine) ids="c0287 c0156 c0265";;
  crefine) ids="c0305 c0308 c0260 c0309";;
  cisc) ids="t0010 t0042 t0089 t0090";;
  echronos) ids="t0001 t0072 t0088 t0133";;
esac
./pm probe-server --long &
pid=$!
for i in $(seq 1 300); do
  grep -qs PROBE_READY state/probe-long/server.log && break
  kill -0 "$pid"
  sleep 1
done
grep -q PROBE_READY state/probe-long/server.log
for id in $ids; do
  echo "Open $id"
  if ./pm probe --long "$id" - <<< 'apply -' >files/open; then exit 1; fi
  grep ' partial ' files/open || { cat files/open; exit 1; }
done
./pm stop probe-long
wait "$pid"
echo "PASS contexts $DATASET"
