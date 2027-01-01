#!/bin/bash
set -euo pipefail
cd /work
mkdir -p /run/native-gate /agent-home/.isabelle/etc
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PYTHONDONTWRITEBYTECODE=1
export PM_NATIVE_SLOTS=2
exec bash -se
