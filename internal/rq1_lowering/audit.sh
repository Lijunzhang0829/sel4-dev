#!/bin/bash
set -euo pipefail
for run in private stage; do
    target=$run
    if [ "$run" = private ]; then target=reference; fi
    cp Census.lean path.sh "$run/"
    cp task/benchmark.json "$run/dataset.json"
    bash build.sh "$run" lake env bash -c 'source /repo/path.sh; lean --run /repo/Census.lean /repo/dataset.json ProofLib.X86.Lowering.Cert' >"$target.raw"
    grep '^{' "$target.raw" >"$target.jsonl"
done
python3 compare.py .
