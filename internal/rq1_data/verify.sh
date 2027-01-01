#!/bin/bash
# Pass isabelle.sh on stdin. See README.md for the remote invocation.
set -euo pipefail
if [[ "$1" == crefine ]]; then
  A=/data/zljj/vero-a-unified/crefine-preparation-20261017-001/crefine-owner-blind-aligned-a-20261025-001/dataset/checker-assets
  R=/data/zljj/regen-runs
  I=$A/isabelle L=$R/codex-crefine-astra63-medium-s10-c4-12h-20261227-001/l4v S=$A/semantic-base H=$A/heaps
  B=$R/proofmason-crefine-a8-auto-8h-20261228-001/task/benchmark.json
  IMG=sha256:65933e97a11542321961efe22999550b79e12cd909d147e50b3554c7517b3f9f
else
  P=reports/proofmason-refine-cost-a6-auto-8h-20261229-001
  asset() { python3 -c 'import sys,json;print(json.load(open(sys.argv[1]))["mounts"][sys.argv[2]])' "$P/protocol.json" "$1"; }
  I=$(asset /workspace/verification/isabelle)
  L=$(asset /sel4-project/verification/l4v)
  S=$(asset /semantic-base)
  H=$(asset /parent-heaps)
  B=$(realpath "$P/task/benchmark.json")
  IMG=sha256:8e7ee430544e004b57343636038d5ce155c128e5ee002a22821cbeaa6f66d324
fi
extra=()
if [[ "$1" == cisc ]]; then
  extra=(-v "$(realpath "$2"):/cisc:ro")
else
  test -f "$B"
  extra=(-v "$B:/input.json:ro")
fi
docker run -i --rm --network none --cpus 5 --memory 20g --pull never \
 -v "$(realpath "$I"):/workspace/verification/isabelle:ro" \
 -v "$(realpath "$L"):/sel4-project/verification/l4v:ro" \
 -v "$(realpath "$S"):/semantic-base:ro" -v "$(realpath "$H"):/parent-heaps:ro" \
 "${extra[@]}" "$IMG" bash -se
