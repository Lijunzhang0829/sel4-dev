#!/bin/bash
# Concurrent gate admission against a 34 GiB cgroup. Children only hold leases.
set -euo pipefail
cd "$(dirname "$0")"
docker run --rm -i --network none --memory 34g --memory-swap 34g --cpus 1 \
    -v "$PWD:/src:ro" sel4-public:tuned bash -se <<'SCRIPT'
set -eu
cp -r /src/work /work
mkdir -p /run/native-gate
echo 4 >/run/native-gate/capacity
export PM_SCHEDULER=adaptive
gate=/src/task/bin/native-gate
PM_SERVICE=resident "$gate" 4 sleep 4 &
resident=$!
for i in 1 2; do
    PM_SERVICE=probe "$gate" 4 sleep 3 &
done
for i in {1..80}; do
    if [[ $(grep -c gate_acquired /work/state/timeline.jsonl 2>/dev/null) == 3 ]]; then break; fi
    sleep .025
done
PM_SERVICE=cold PM_HEAP_MB=3000 "$gate" 4 true
wait "$resident"
wait
python3 - <<'PY'
import json
busy = {}
high = pressure = completed = 0
for event in map(json.loads,open('/work/state/timeline.jsonl')):
    kind = event['event_type']
    if kind=='gate_acquired':
        busy[event['gate_id']] = 18 if event['service']=='resident' else 7
        high = max(high,sum(busy.values()))
    if kind=='memory_pressure':
        assert (event['reserved_gib'],event['requested_gib'])==(32,7), event
        pressure += 1
    if kind=='gate_released':
        assert event['returncode']==0
        del busy[event['gate_id']]
        completed += 1
assert pressure==1 and high==32 and not busy and completed==4
assert dict(line.split() for line in open('/sys/fs/cgroup/memory.events'))['oom_kill']=='0'
print('32 + 7 GiB blocked, all four jobs admitted in turn, no OOM kill')
PY
SCRIPT
