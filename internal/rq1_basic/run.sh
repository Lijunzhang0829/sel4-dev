#!/bin/bash
set -euo pipefail
K=internal/rq1_basic
name=$1
stage=$(realpath "$2")
mode=${3:-smoke}
python3 -B "$K/verify_stage.py" "$stage" "$name" "$mode"
source <(sed '/^extra=/,$d' internal/rq1_data/verify.sh)
extra=()
case "$name" in
  echronos|cisc)
    d=$(realpath "reports/pm-internal/rq1-data/semantic/$name")
    S=$d/base
    platform=polyml-5.9.1_x86_64_32-linux
    extra=(-v "$d/heaps/$platform/Semantic_Base:/parent-heaps/$platform/Semantic_Base:ro") ;;
  refine|crefine) extra=(-v "$(realpath "$L"):/sel4-project/verification/l4v:ro");;
  *) exit 2;;
esac
args=(-v "$stage/task:/task:ro")
case "$mode" in
  smoke)
    args+=(-v "$stage/work:/seed:ro")
    exec < "$K/smoke.sh"
    cmd=(bash -se) ;;
  cli)
    args+=(-v "$stage/work:/work:ro" --tmpfs /work/state:exec --tmpfs /work/files:exec
           -v "$PWD/$K/cli.sh:/cli.sh:ro")
    cmd=(bash /cli.sh) ;;
  *) exit 2;;
esac
docker run --rm -i --network none --cpus 3 --memory 22g --pull never -e DATASET="$name" \
 "${args[@]}" \
 -v "$(realpath "$I"):/workspace/verification/isabelle:ro" \
 -v "$(realpath "$S"):/semantic-base:ro" -v "$(realpath "$H"):/parent-heaps:ro" \
 "${extra[@]}" "$IMG" "${cmd[@]}"
