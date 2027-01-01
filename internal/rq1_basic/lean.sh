#!/bin/bash
set -euo pipefail
K=$(realpath "$(dirname "$0")")
L=$(realpath "$K/../../reports/pm-internal/rq1-lean/lean-4.21.0-linux")
IMG=sha256:5d617d87925d3af2acb4b145faa27dea0e454ef9e87b091b97ac8bcfdadafe95
if ! docker image inspect "$IMG" >/dev/null 2>&1; then
  IMG=sha256:9a7765b36773a37061455b332f18e265e7f58f6fea9c419a550d2a8b0e9db834
fi
args=()
for file in pm basic_cli.py lean_backend.py Worker.lean Audit.lean contracts.py; do
  args+=(-v "$K/$file:/basic/$file:ro")
done
if [[ -n "${LEAN_DEPS:-}" ]]; then
  args+=(-v "$(realpath -e "$LEAN_DEPS"):/deps:ro")
fi
docker run --rm -i --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
 --pids-limit 256 --cpus 4 --memory 6g --user 65534:65534 --tmpfs /tmp:size=1g --tmpfs /work:size=256m,mode=1777 \
 -v "$(realpath -e "$1"):/task/benchmark.json:ro" \
 -v "$L/bin:/lean/bin:ro" -v "$L/lib:/lean/lib:ro" "${args[@]}" \
 -e LEAN_PATH=/deps -e HOME=/tmp -w /work "$IMG" bash -c '
 set -e
 export PATH="/lean/bin:$PATH"
 ln -s /basic/pm ./pm
 mkdir files
 exec bash -se -o pipefail'
