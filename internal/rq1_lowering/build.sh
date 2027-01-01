#!/bin/bash
set -eu
run=$1
shift
docker run --rm --network none --cpus 6 --memory 50g --pids-limit 2048 --user "$(id -u):$(id -g)" --cap-drop=ALL --security-opt no-new-privileges -e LEAN_NUM_THREADS=6 -e HOME=/tmp -v "$PWD/private/lean-4.37.0-linux:/lean:ro" -v "$PWD/$run:/repo" -w /repo/src/ProofLib/X86 sha256:5d617d87925d3af2acb4b145faa27dea0e454ef9e87b091b97ac8bcfdadafe95 bash -c 'export PATH=/lean/bin:$PATH; lean --version; exec "$@"' -- "$@"
