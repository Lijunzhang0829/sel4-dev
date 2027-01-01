#!/bin/bash
set -euo pipefail
export PM_WORK=$PWD/base-audit
bash run.sh <<'CHECK'
python3 - <<'PY'
import json,subprocess
s=json.load(open('/task/benchmark.json'))
mods=[f[:-3].replace('/','.') for f in s['base'] if f.endswith('.vo')]
assert len(mods)==336
subprocess.run(['coqchk','-silent','-o','-R','/base/LayerSem','LayerSem',
                '-R','/base/SeKVMProof/Proof','SeKVMProof.Proof',*mods],check=True)
print('BASE_KERNEL_OK',len(mods))
PY
CHECK
