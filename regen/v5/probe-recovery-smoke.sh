#!/bin/bash
# Recheck the archived prefix states on new services. Never send historical bodies.
set -euo pipefail
assets=$(realpath "$1")
run=$(realpath "$2")
cd "$(dirname "$0")"
docker run -i --rm --network none --cpus 5 --memory 17g --memory-swap 17g \
  -v "$PWD:/src:ro" -v "$(realpath "$assets/isabelle"):/workspace/verification/isabelle:ro" \
  -v "$(realpath "$assets/l4v"):/sel4-project/verification/l4v:ro" \
  -v "$(realpath "$assets/semantic-base"):/semantic-base:ro" \
  -v "$run/work/state/probe:/old/probe:ro" -v "$run/work/state/probe-long:/old/probe-long:ro" \
  -v "$run/task/benchmark.json:/old/benchmark.json:ro" \
  -v "$(realpath "$assets/heaps"):/parent-heaps:ro" sel4-public:tuned bash -se <<'SCRIPT'
cp -r /src/work /work
cp -r /src/task /task
cp /old/benchmark.json /task/
cd /work
mkdir -p /run/native-gate /agent-home/.isabelle/etc
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_NATIVE_SLOTS=2 PM_AGENT=reconstruction PM_SCHEDULER=adaptive
PYTHONPATH=/src/prewarm timeout 2400 python3 -B - <<'CHECK'
import json,time,shutil
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import load
lanes = ('probe','probe-long')
for lane in lanes:
    d=load.STATE/lane
    d.mkdir(parents=True,exist_ok=True)
    orig=Path('/old')/lane
    shutil.copyfile(orig/'prefixes.json',d/'prefixes.json.previous.1')
    for p in orig.glob('*/input'):
        dest=d/p.parent.name
        dest.mkdir()
        shutil.copyfile(p,dest/'input')
start=time.monotonic()
for lane in lanes:
    load.spawn('probe-server',*(['--long'] if lane=='probe-long' else []))
def restore(lane):
    log=load.STATE/lane/'server.log'
    load.await_ready(lambda: log.exists() and b'PROBE_READY' in log.read_bytes())
    return load.restore_prefixes(lane,1)
with ThreadPoolExecutor(2) as workers:
    data=dict(zip(lanes,workers.map(restore,lanes)))
print(json.dumps(dict(lanes=data,wall_seconds=time.monotonic()-start)),flush=True)
for lane in lanes:
    (load.STATE/lane/'stop').touch()
for proc in load.children:
    assert proc.wait(timeout=60)==0
CHECK
SCRIPT
