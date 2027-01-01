#!/bin/bash
set -euo pipefail
sha256sum -c --quiet freeze.sha256
export PM_WORK="$PWD/check"
source run.sh
docker run --rm "${opts[@]}" -v "$PWD/census.py:/census.py:ro" "$image" \
    python3 -I -B /census.py >logs/census 2>&1
tail -1 logs/census
bash run.sh <smoke.sh >logs/smoke 2>&1
tail -1 logs/smoke
