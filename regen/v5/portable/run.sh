#!/bin/bash
set -euo pipefail
repo=$(realpath "$(dirname "$0")/../../..")
bundle=$(realpath -e "$1")
(cd "$repo" && python3 -B -m regen.v5.portable.stage verify "$bundle")
source "$repo/basic/run.sh"
basic_run "$bundle/verifier" normal -v "$bundle/method:/method:ro" \
    -v "$bundle/method/pm:/usr/local/bin/pm:ro" -e PM_MAX_AGENTS
