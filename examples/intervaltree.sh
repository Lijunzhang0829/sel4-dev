#!/usr/bin/env bash
# Run from the proofmason-v4 repository root. No external model calls by default.
set -euo pipefail
src=$(realpath "${1:?prepared Intervaltree dataset directory required}")
out=$(realpath -m "${2:?new experiment directory required}")
mode=${3:-offline}
case "$mode" in
  offline) ;;
  model) : "${REGEN_MODEL_CONFIG:?set a pinned model configuration}" ;;
  *) echo "Expected offline or model" >&2; exit 2 ;;
esac
mkdir -p "$(dirname "$out")"
mkdir "$out"
cp -a "$src" "$out/dataset"
dataset="$out/dataset"
assets="$dataset/checker-assets"
if [[ ! -d "$assets/heaps" ]]; then
  mkdir "$assets/heaps"
  docker run --rm --network none --entrypoint bash \
    -v "$assets/semantic-base:/semantic-base:ro" \
    -v "$(realpath "$assets/isabelle"):/workspace/verification/isabelle:ro" \
    sel4-public:tuned -c '
      set -e
      /workspace/verification/isabelle/bin/isabelle build -b -j1 -o threads=2 \
        -o document=false -d /semantic-base Intervaltree_Project_Base >&2
      cd /root/.isabelle/heaps
      tar -cf - */{Pure,HOL,Intervaltree_Definitions,Intervaltree_Project_Base} \
        */log/{Pure,HOL,Intervaltree_Definitions,Intervaltree_Project_Base}.{db,gz}
    ' | tar -C "$assets/heaps" -xf -
fi
if [[ "$mode" == model ]]; then
  planner=(--model gpt-6.2-sol)
  worker=(--model gpt-6.2-sol)
else
  planner=(--single-theory)
  worker=(--worker-command "$(python3 -c 'import json; print(json.dumps(["python","-c",open("examples/intervaltree_worker.py").read()]))')")
fi
python3 -m regen plan "$out/plan" --dataset "$dataset" "${planner[@]}" \
  --spec spec_overlaps_symm --spec spec_overlaps_self_nonempty --spec spec_overlaps_self_empty
python3 -m regen run "$out/run" --bundle "$out/plan/bundle" --dataset "$dataset" \
  --workers 1 --slots 1 --worker-timeout 240 --limits '{"wall_seconds":900,"max_dispatches":1,"tokens":350000}' \
  "${worker[@]}" >"$out/run.log" 2>&1
python3 -m regen export "$out/run" "$out/repository"
python3 examples/intervaltree_report.py "$out/plan" "$out/run" | tee "$out/summary.json"
