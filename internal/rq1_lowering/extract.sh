#!/bin/bash
# Run inside build.sh in the reference checkout. Never mount this checkout in generation.
set -euo pipefail
source /repo/path.sh
mkdir -p /repo/spans
for f in Lowering/*.lean; do
    name=$(basename "$f" .lean)
    lean -j2 --run /repo/Extract.lean "$f" "ProofLib.X86.Lowering.$name" >"/repo/spans/$name.tmp"
    mv "/repo/spans/$name.tmp" "/repo/spans/$name.txt"
    echo "$name $(grep -c '^SPAN ' "/repo/spans/$name.txt" || :)"
done
