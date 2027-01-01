#!/bin/bash
set -euo pipefail
# Run in a fresh isolated container with no reference proofs.
./pm resources
./pm list > files/goals
wc -l files/goals
./pm show s0003 --statement
./pm serve --lane 2 >files/resident 2>&1 &
r=$!
./pm probe-server >files/probe 2>&1 &
p=$!
for i in {1..60}; do
    if grep -q READY files/probe && grep -q READY files/resident; then break; fi
    sleep 1
done
./pm resources
for flag in --step-cache --step-cache --no-step-cache; do
    time echo 'Check nat.' | ./pm probe s0003 --raw "$flag"
done
if echo 'admit.' | ./pm check s0003; then exit 1; fi
if echo 'idtac.' | ./pm check s0003 --resident --lane 2; then exit 1; fi
if echo 'exact I.' | ./pm probe s0003; then exit 1; fi
if ./pm build --full; then exit 1; fi
./pm probe-server --lane 3 >files/p3 2>&1 &
./pm serve --lane 4 >files/r4 2>&1 &
for i in {1..60}; do
    if grep -q READY files/p3 && grep -q READY files/r4; then break; fi
    sleep 1
done
./pm resources |python3 -c 'import json,sys;x=json.load(sys.stdin);print(x);assert x["free"]==0'
if echo 'idtac.' | ./pm check s0003 --timeout 2 2>files/block; then exit 1; fi
grep 'checker timeout' files/block
./pm stop probe --lane 3
./pm stop resident --lane 4
./pm stop probe
./pm stop resident --lane 2
wait "$p" "$r"
./pm resources
echo SMOKE_OK
