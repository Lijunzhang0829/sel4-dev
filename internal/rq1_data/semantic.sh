#!/bin/bash
set -euo pipefail
K=internal/rq1_data
D=reports/pm-internal/rq1-data
name=$1
[[ $name == cisc || $name == echronos ]] || exit 2
[[ ${2:-build} =~ ^(build|test|smoke)$ ]] || exit 2
if [[ ${2:-build} == build ]]; then python3 -B "$K/semantic.py" "$name"; fi
dir=$(realpath "$D/semantic/$name")
mkdir -p "$dir/heaps"
source <(sed '/^extra=/,$d' "$K/verify.sh")
{
sed '/^if test -d/,$d' "$K/isabelle.sh"
cat <<'EOF'
echo 'ISABELLE_HEAPS="/output"' >> "$HOME/.isabelle/etc/settings"
if [[ $mode == build ]]; then
  isabelle build -v -b -o threads=4 -o quick_and_dirty=false -D /base || { isabelle build_log -H Error Semantic_Base; exit 1; }
fi
if [[ $mode == build || $mode == test ]]; then
  isabelle build -o threads=3 -o quick_and_dirty=false -d /base -D /test || { isabelle build_log -H Error Check; exit 1; }
fi
if [[ $mode == smoke ]]; then bash /services.sh; fi
EOF
} | docker run -i --rm --network none --cpus 5 --memory 15g --pull never -e mode="${2:-build}" \
 -e dataset="$name" -v "$PWD/$K/services.sh:/services.sh:ro" -v "$PWD/reports/pm-internal/basic-baseline/src/regen/v5/work:/basic:ro" \
 -v "$(realpath "$I"):/workspace/verification/isabelle:ro" -v "$(realpath "$H"):/parent-heaps:ro" \
 -v "$dir/base:/base:ro" -v "$dir/test:/test:ro" -v "$dir/heaps:/output" "$IMG" bash -se
