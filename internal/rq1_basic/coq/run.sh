#!/bin/bash
# Run from the machine B project root. No source tree, reference objects or model credentials.
set -euo pipefail
: "${PM_WORK:?set PM_WORK to an isolated work directory}"
mkdir -p "$PM_WORK"
PM_WORK=$(realpath "$PM_WORK")
mkdir -p "$PM_WORK/files"
ln -sfn /basic/pm "$PM_WORK/pm"
opts=(--network none --read-only --cap-drop ALL --security-opt no-new-privileges
      --pids-limit 256 --cpus "${PM_CPUS:-4}" --cpu-shares 512 --memory "${PM_RAM:-12g}"
      --memory-swap "${PM_RAM:-12g}" --user "$(id -u):$(id -g)" --tmpfs /tmp:size=3g,mode=1777
      -e HOME=/tmp -e LC_ALL=C.UTF-8 -w /work -v "$PWD/dataset/task:/task:ro"
      -v "$PWD/dataset/base:/base:ro" -v "$PWD/basic:/basic:ro" -v "$PM_WORK:/work")
image=$(cat image.id)
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    docker run --rm -i "${opts[@]}" "$image" bash -se
fi
