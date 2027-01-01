#!/bin/bash
# Standard input is this script, executed only in the disposable verifier.
set -euo pipefail
export HOME=/agent-home
mkdir -p "$HOME/.isabelle/etc"
cat >"$HOME/.isabelle/etc/settings" <<'SETTINGS'
ML_OPTIONS="-H 256 --maxheap 8192 --stackspace 64 --gcthreads 4"
ISABELLE_TOOL_JAVA_OPTIONS="-Djava.awt.headless=true -Xms128m -Xmx2g -Xss8m"
init_components "/root/.isabelle/contrib" "$ISABELLE_HOME/Admin/components/main"
init_components "/root/.isabelle/contrib" "$ISABELLE_HOME/Admin/components/bundled"
ISABELLE_HEAPS_SYSTEM="/parent-heaps"
SETTINGS
export L4V_ARCH=ARM PATH="/workspace/verification/isabelle/bin:$PATH"
if test -d /cisc; then
  isabelle build -o threads=4 -D /cisc
  exit
fi
mkdir -p /tmp/rq1
cd /tmp/rq1
python3 - <<'PY'
from pathlib import Path
import json,hashlib
data=json.load(open('/input.json'))
base=data['base_import']
assert base in ('Semantic_Base.Semantic_Root','CRefine_Semantic_Base.Semantic_Root')
parent=base.split('.')[0]
Path('ROOT').write_text('session RQ1 = '+parent+' +\n  theories Statements\n')
lines=['theory Statements imports "'+base+'" begin']
groups={}
for c in data['contracts']:
    groups.setdefault(tuple(c['context']), []).append(c)
for ctx, contracts in groups.items():
    lines.extend(ctx)
    for c in contracts:
        lines += [c['statement'],'oops']
    lines.extend(['end'] * len(ctx))
    print('context',ctx, 'count',len(contracts))
Path('Statements.thy').write_text('\n'.join(lines+['end','']))
print('targets',len(data['contracts']),'sha256',hashlib.sha256(Path('/input.json').read_bytes()).hexdigest())
PY
parent=$(awk '/^session/{print $4}' ROOT)
sha256sum /parent-heaps/*/"$parent"
isabelle process -d /sel4-project/verification/l4v -d /semantic-base -l "$parent" -o threads=2 -o quick_and_dirty=false -o parallel_proofs=0 -e 'Runtime.toplevel_program (fn () => (ignore (Thy_Info.use_theories (Options.default ()) "RQ1" [("Statements",Position.none)]); writeln "RQ1_COMPLETE"))'
