#!/bin/bash
# Offline verification of a complete export in a separate container with empty state.
set -euo pipefail
K=$(realpath "$(dirname "$0")")
python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))))' "$1" |
{
    echo "cat >files/selection <<'END_BATCH'"
    cat
    echo END_BATCH
    cat <<'PY'
PYTHONPATH=/basic python3 -B - <<'VERIFY'
import json
from pathlib import Path
from contracts import plan
import lean_inplace
spec=json.loads(Path('/task/benchmark.json').read_bytes())
batch=lean_inplace.normalize(json.loads(Path('files/selection').read_bytes()))
ordered=plan(spec,batch)
if len(ordered)!=len(spec['contracts']):
    raise ValueError('incomplete submission')
print(lean_inplace.compile_modules(spec,ordered))
VERIFY
PY
} | bash "$K/lowering.sh"
