#!/bin/bash
# Run the staged verifier with explicit, read-only checker assets.
set -euo pipefail
# Sourced runners may add read-only tool mounts without touching the verifier.
basic_run() {
local here package key
here=$(dirname "$(realpath "${BASH_SOURCE[0]}")")
package=$(realpath -e "$1")
python3 -B "$here/stage.py" verify "$package" >&2
key=$(cat "$package/checker")
local mode=$2
shift 2
args=("$@" --rm -i --network none --pull never --cpus "${CPUS:-4}" --memory "${RAM:-22g}")
mount_ro() { args+=(-v "$(realpath -e "$1"):$2:ro"); }
case "$key" in
  refine|crefine|echronos|cisc)
    mount_ro "$package/task" /task
    mount_ro "$ISABELLE" /workspace/verification/isabelle
    mount_ro "$SEMANTIC_BASE" /semantic-base
    mount_ro "$HEAPS" /parent-heaps
    if [[ $key == cisc || $key == echronos ]]; then
      platform=polyml-5.9.1_x86_64_32-linux
      mount_ro "$DATASET_HEAPS/$platform/Semantic_Base" "/parent-heaps/$platform/Semantic_Base"
    else
      mount_ro "$L4V" /sel4-project/verification/l4v
    fi
    args+=(-e DATASET="$key")
    if [[ $mode == smoke ]]; then
      mount_ro "$package/work" /seed
      exec docker run "${args[@]}" "$IMAGE" bash -se < "$here/tests/smoke.sh"
    fi
    python3 -c 'import json,sys;sys.exit(int(bool(json.load(open(sys.argv[1])).get("smoke_only"))))' "$package/task/profile.json"
    mount_ro "$package/work" /work
    args+=(--tmpfs /work/state:exec --tmpfs /work/files:exec -w /work)
    exec docker run "${args[@]}" "$IMAGE" bash -ec '
      mkdir -p /run/native-gate /agent-home/.isabelle/etc
      cp /task/settings /agent-home/.isabelle/etc/settings
      export PATH="/task/bin:$PATH" L4V_ARCH=ARM PYTHONDONTWRITEBYTECODE=1 PM_NATIVE_SLOTS=4
      exec bash -se -o pipefail'
    ;;
  lean|lowering|coq)
    mount_ro "$package/basic" /basic
    args+=(--read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 384
           --user "$(id -u):$(id -g)" --tmpfs /tmp:size=3g,mode=1777 --tmpfs /work:size=1g,mode=1777
           -e HOME=/tmp -e LC_ALL=C.UTF-8 -w /work)
    if [[ $key == coq ]]; then
      mount_ro "$DATASET/task" /task
      mount_ro "$DATASET/base" /base
    else
      mount_ro "$LEAN/bin" /lean/bin
      mount_ro "$LEAN/lib" /lean/lib
      if [[ $key == lowering ]]; then
        (cd "$DATASET"; echo '8e0e1e57eb2fad5f6a94613a984b3c0b7da338d2757f8f76997f659a64e08b0c  task/benchmark.json
e0453d7bc7edbaaf3d4c72c89d688e001f376576a9b3ac9022b1002b39508d38  reference.jsonl' |sha256sum -c --quiet)
        mount_ro "$DATASET/task" /task
        mount_ro "$DATASET/reference.jsonl" /baseline.jsonl
        for p in AsmCore X86 ProofLib/Core ProofLib/X86; do
          mount_ro "$DATASET/stage/src/$p/.lake/build/lib/lean" "/deps/$p"
        done
      else
        mount_ro "${TASK:-$here/datasets/std.json}" /task/benchmark.json
        if [[ -n ${LEAN_DEPS:-} ]]; then mount_ro "$LEAN_DEPS" /deps; fi
        args+=(-e LEAN_PATH=/deps)
      fi
    fi
    exec docker run "${args[@]}" "$IMAGE" bash -ec '
      export PATH="/lean/bin:$PATH"
      mkdir files
      ln -s /basic/pm pm
      exec bash -se -o pipefail'
    ;;
  *) exit 2 ;;
esac
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  basic_run "$1" "${2:-}"
fi
