#!/usr/bin/env bash
# Standalone experiment. Scoring uses completed local artifacts, never starts Codex.
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd)
base=$(realpath "$1")
assets=$(realpath "$2")
work=$(realpath -m "$3")
out=$(realpath "$src/../../../docs/pm-v5/lemma-assessment")
mkdir "$work"
python3 -B "$out/history.py" "$base" > "$work/history.json"
python3 -B "$src/prepare.py" "$base" "$work/inputs"
python3 -B "$src/simplifier.py" select "$base" "$work" "$out"
python3 -B "$src/helpers.py" select "$base" "$work" "$out"
python3 -B "$src/exposure.py" select "$work" "$work"
# Use four independent 3-CPU, 11-GiB ceilings at most. Set PARALLEL=1 for serial replay.
export PYTHONDONTWRITEBYTECODE=1
run_native() {
    local dataset=$1 log=$2
    shift 2
    python3 -B "$src/native.py" "$assets" "$base" "$work/$dataset" "$work/$log.log" "$@"
}
if [[ ${PARALLEL:-1} == 4 ]]; then
    run_native inputs/0 result0 & a=$!
    run_native inputs/1 result1 & b=$!
    run_native inputs/0 fast0 --fast & c=$!
    run_native inputs/1 fast1 --fast & d=$!
    wait "$a"
    wait "$b"
    wait "$c"
    wait "$d"
else
    for n in 0 1; do
        run_native "inputs/$n" "result$n"
        run_native "inputs/$n" "fast$n" --fast
    done
fi
run_native simp simp-commands --simplify
run_native simp simp-methods --simplify --fast
run_native helpers helpers-methods --fast
run_native helpers helpers-commands
run_native exposed exposed-commands --simplify
run_native exposed exposed-methods --simplify --fast
python3 -B "$src/retry.py" "$work"
run_native retry retry-commands --simplify --retry
run_native retry retry-methods --simplify --fast --retry
run_native helpers rewrite-helper-methods --simplify --fast
run_native helpers rewrite-helper-commands --simplify
python3 -B "$src/sensitivity.py" select "$base" "$work" "$work"
run_native sensitivity sensitivity --validate
python3 -B "$src/sensitivity.py" score "$base" "$work" "$work"
python3 -B "$src/confirm.py" generate "$base" "$work" "$work"
run_native confirm confirm --validate
python3 -B "$src/confirm.py" score "$base" "$work" "$work"
python3 -B "$src/score.py" "$work" "$work"
python3 -B "$src/diagnostic.py" "$work"
python3 -B "$src/queue_replay.py" "$base" "$work" "$work"
python3 -B "$src/simplifier.py" score "$base" "$work" "$work"
python3 -B "$src/helpers.py" score "$base" "$work" "$work"
python3 -B "$src/exposure.py" score "$work" "$work"
python3 -B "$src/policy.py" "$base" "$work" "$work"
