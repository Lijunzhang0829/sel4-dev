#!/bin/bash
# Run from v2/ with a trusted copy of a *generated* pilot selection.
set -euo pipefail
export PM_WORK=$(mktemp -d "$PWD/test.XXXXXXXX")
cp "${1:?generated selection}" "$PM_WORK/generated"
bash run.sh <<'TEST'
python3 - <<'PY'
import json
a=json.load(open("generated"))
for k,v in a.items():
    open("files/"+k,"w").write(v["proof"])
json.dump({"s0002":a["s0002"],"s0003":a["s0003"],"s0004":a["s0004"],"s0005":"idtac."},open("files/mixed","w"))
PY
./pm serve >files/resident 2>&1 &
./pm probe-server >files/probe 2>&1 &
for i in {1..60}; do
    if grep -q READY files/probe && grep -q READY files/resident; then break; fi
    sleep 1
done
if ./pm check s0004 files/s0004 --resident; then exit 1; fi
time ./pm check s0714 files/s0714 --resident >r1
time ./pm check s0714 files/s0714 --resident >r2
./pm accept "$(cut -d' ' -f1 r1)" >files/a 2>&1 & a=$!
./pm accept "$(cut -d' ' -f1 r2)" >files/b 2>&1 & b=$!
n=0
if wait $a; then n=$((n+1)); fi
if wait $b; then n=$((n+1)); fi
test "$n" = 1
cat files/a files/b
echo 'Check nat. Print nat.'|./pm probe s0004 --raw
if echo 'Check f_get_cur_vcpu_id_refine_high.' | ./pm probe s0004 --raw; then exit 1; fi
./pm check-batch files/mixed --partial --resident >partial
key=$(cut -d' ' -f1 partial)
./pm inspect "$key" | python3 -c 'import json,sys;d=json.load(sys.stdin);assert sorted(d["failures"])==["s0005"] and len(d["batch"])==3'
if ./pm accept "$key"; then exit 1; fi
./pm accept "$key" --partial
echo 'Check f_get_cur_vcpu_id_refine_high.' | ./pm probe s0004 --raw
./pm probe s0004 --warm-prefix
./pm check s0003 files/s0003 --resident
if echo 'idtac.'|./pm check s0003 --resident; then exit 1; fi
if echo 'admit.' | ./pm probe s0003; then exit 1; fi
./pm check s0001 files/s0001 --resident >code
./pm accept "$(cut -d' ' -f1 code)"
./pm export >selected
python3 -c 'import json;assert json.load(open("selected"))==json.load(open("generated"))'
./pm checkpoint s0004 --expected-reuse 2 >ck
./pm stop resident
./pm stop probe
wait
./pm serve --checkpoint "$(cut -d' ' -f1 ck)" >files/restarted 2>&1 &
for i in {1..60}; do if grep -qs READY files/restarted; then break; fi; sleep 1; done
./pm check-batch generated --resident
./pm stop resident
wait
./pm build
echo INTEGRATION_OK
TEST
