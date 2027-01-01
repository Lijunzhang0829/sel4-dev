#!/bin/bash
set -euo pipefail
K=$(realpath "$(dirname "$0")")
D=$(realpath -e "$K/../../reports/pm-internal/x86-lowering")
L=$D/private/lean-4.37.0-linux
img=sha256:5d617d87925d3af2acb4b145faa27dea0e454ef9e87b091b97ac8bcfdadafe95
cd "$D"
echo '8e0e1e57eb2fad5f6a94613a984b3c0b7da338d2757f8f76997f659a64e08b0c  task/benchmark.json
e0453d7bc7edbaaf3d4c72c89d688e001f376576a9b3ac9022b1002b39508d38  reference.jsonl' | sha256sum -c --quiet
args=()
for f in pm basic_cli.py contracts.py lean_inplace.py Census.lean; do
    args+=(-v "$K/$f:/basic/$f:ro")
done
for p in AsmCore X86 ProofLib/Core ProofLib/X86; do
    args+=(-v "$D/stage/src/$p/.lake/build/lib/lean:/deps/$p:ro")
done
docker run --rm -i --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --pids-limit 512 --cpus 6 --memory 24g --user 65534:65534 --tmpfs /tmp:size=4g,mode=1777 \
    --tmpfs /work:size=512m,mode=1777 -v "$L/bin:/lean/bin:ro" -v "$L/lib:/lean/lib:ro" \
    -v "$D/task:/task:ro" -v "$D/reference.jsonl:/baseline.jsonl:ro" "${args[@]}" \
    -e HOME=/tmp -e LEAN_NUM_THREADS=4 -w /work "$img" bash -c '
    set -eu
    export PATH="/lean/bin:$PATH"
    ln -s /basic/pm pm
    mkdir files
    lean --version | grep -q "version 4.37.0,"
    exec bash -se -o pipefail'
