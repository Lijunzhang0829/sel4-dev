#!/bin/bash
set -euo pipefail
test ! -e freeze.sha256
python3 - <<'PY'
from pathlib import Path
import hashlib,json,re
task=Path('dataset/task')
s=json.loads((task/'benchmark.json').read_text())
assert len(s['contracts'])==851 and len(s['templates'])==422 and len(s['base'])==672
for root,entries in [(task/'templates',s['templates']),(Path('dataset/base'),s['base'])]:
    assert set(entries)=={str(p.relative_to(root)) for p in root.rglob('*') if p.is_file()}
    for f,digest in entries.items():
        p=root/f
        assert not p.is_symlink() and hashlib.sha256(p.read_bytes()).hexdigest()==digest
        if f.endswith('.v'):
            assert not re.search(r'\b(?:Admitted|admit|give_up)\b',p.read_text()), f
assert not list(Path('dataset/base').rglob('*Proof.vo'))
assert not list(Path('dataset/base').rglob('*Proof.v'))
assert not list(task.rglob('*.vo'))
assert all(k in {'templates','benchmark.json'} for k in [p.name for p in task.iterdir()])
PY
sha256sum basic/* image.id dataset/task/benchmark.json prepare.py strict.py base.sh census.py \
  assumptions.py run.sh audit.sh pilot.sh pilot.prompt >freeze.sha256
