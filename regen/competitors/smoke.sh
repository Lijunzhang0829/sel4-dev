#!/bin/bash
# Executed inside an isolated Docker container on two trivial test contracts.
set -euo pipefail
cd /work
mkdir -p /run/native-gate /agent-home/.isabelle/etc
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_NATIVE_SLOTS=4
coord() { python3 /task/coord.py "$@"; }
echo 'lemma tiny_help: "True" by simp' >files/aux
echo 'by (rule tiny_help)' >files/result
if [[ $1 == alpha ]]; then
    coord architect plan 'provider then consumer'
    coord root team lead1 w1
    coord root team lead2 w2
    coord lead1 assign w1 c0001
    coord lead2 assign w2 c0002
else
    coord h1 post c0001 50 'lemma tiny_help: "True"'
    coord h2 offer aux1 'by simp'
    coord h3 lock c0001
fi
for key in c0001 c0002; do
    opts=(--aux files/aux)
    actor=w1
    if [[ $key == c0002 ]]; then
        echo 'by (rule tiny_provider)' >files/result
        opts=(--dep c0001)
        actor=w2
    fi
    ./pm check "$key" files/result "${opts[@]}" | tee files/check
    run=$(awk 'NR==1{print $1}' files/check)
    if [[ $1 == alpha ]]; then
        coord "$actor" submit "$run"
        coord integrator commit "$run"
    else
        coord h1 commit "$run"
    fi
done
./pm status | grep '2 checked, 2 selected, 2 total'
./pm build
test -L state/refine/built
