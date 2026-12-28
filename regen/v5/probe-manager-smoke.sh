#!/bin/bash
# One-slot lifecycle smoke. Synthetic input, no model or campaign state.
set -euo pipefail
assets=$(realpath "$1")
cd "$(dirname "$0")"
docker run -i --rm --pull=never --network none --cpus 2 --memory 12g --memory-swap 12g \
  -v "$PWD/work:/src/work:ro" -v "$PWD/task:/src/task:ro" \
  -v "$(realpath "$assets/isabelle"):/workspace/verification/isabelle:ro" \
  -v "$(realpath "$assets/l4v"):/sel4-project/verification/l4v:ro" \
  -v "$(realpath "$assets/semantic-base"):/semantic-base:ro" \
  -v "$assets/heaps:/parent-heaps:ro" sel4-public:tuned bash -se <<'SCRIPT'
cp -r /src/work /work
cp -r /src/task /task
cd /work
mkdir -p /run/native-gate /agent-home/.isabelle/etc state/probe
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM PM_NATIVE_SLOTS=1 PM_AGENT=smoke PM_MANAGED_PROBE=1
cat >/task/benchmark.json <<'JSON'
{"benchmark_id":"managed-probe","contracts":[{"id":"c0001","name":"pm_demo","context":[],"statement":"lemma pm_demo: \"True\""}]}
JSON
python3 -Bu - <<'PY'
import json, os, subprocess as sp, sys, time
from pathlib import Path
from health import locked
from routing import generation
lane = Path('state/probe')
manager = sp.Popen([sys.executable,'-B','manager.py'], env=dict(os.environ,PM_AGENT='checker-manager'))

def until(test):
    end = time.monotonic()+30
    while not test():
        assert manager.poll() is None and time.monotonic()<end
        time.sleep(.05)

def probe(*flags):
    p = sp.run(['./pm','probe','c0001',*flags], input='by simp\n', text=True, timeout=90)
    assert p.returncode == 0

try:
    until(lambda: locked(Path('state/refine/probe-manager.lock')))
    assert not locked(lane/'server.lock')
    probe()
    first = generation(lane)
    assert first and (lane/'loaded').read_text()==first
    (lane/'stop').touch()
    time.sleep(.2)
    probe('--long')
    assert generation(lane)==first
    Path('slow').write_text(r'ML \<open>OS.Process.sleep (Time.fromSeconds 2)\<close>')
    pending = sp.Popen(['./pm','probe','--raw','--base'], stdin=open('slow'))
    until(lambda: (lane/'request').exists())
    sp.run(['./pm','probe','--rotate'], check=True)
    assert pending.wait(timeout=10)==0
    until(lambda: not locked(lane/'server.lock'))
    assert (lane/'stop').read_text()==first
    probe()
    assert generation(lane)!=first
    sp.run(['/task/bin/native-gate','1','/bin/true'], check=True, timeout=30,
           env=dict(os.environ,PM_SERVICE='cold',PM_HEAP_MB='3000'))
    until(lambda: not locked(lane/'server.lock'))
    rows = list(map(json.loads, Path('state/timeline.jsonl').read_text().splitlines()))
    assert [e['status'] for e in rows if e['event_type']=='probe_finished']==['finished']*4
    assert [e['reason'] for e in rows if e['event_type']=='managed_probe_stop']==['rotation','capacity']
    assert not Path('state/refine/selected.json').exists()
    print('PASS managed Probe, unscoped stop, in-flight rotation, new generation and one-slot gate')
except BaseException:
    if (lane/'server.log').exists():
        print((lane/'server.log').read_text()[-2500:])
    raise
finally:
    manager.terminate()
    manager.wait(timeout=5)
PY
SCRIPT
