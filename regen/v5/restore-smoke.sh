#!/bin/bash
# Validate real bookkeeping and the pause path on a disposable, disconnected copy.
set -euo pipefail
stage=$(realpath "$1")
image=$(python3 -c 'import json,sys,subprocess; p=json.load(open(sys.argv[1])); print(subprocess.check_output(["docker","inspect","-f","{{.Image}}",p["previous_container"]],text=True).strip())' "$stage/log/resume.json")
docker run --rm -i --network none --cpus 1 --memory 1g --memory-swap 1g \
    -v "$stage:/checkpoint:ro" "$image" bash -se <<'SCRIPT'
set -eu
mkdir -p /internal /runtime
cp -a /checkpoint/{log,agent-home,task,work} /
cp -a /checkpoint/tooling /internal/
test ! -e /agent-home/.codex/auth.json
export HARNESS_UID=$(stat -c %u /agent-home/.codex)
export HARNESS_GID=$(stat -c %g /agent-home/.codex)
read -r CAMPAIGN_ID CAMPAIGN_SECONDS PM_ARM PM_CHECKER_POLICY EXPECTED_THREAD < <(python3 -c 'import json;r=json.load(open("/log/resume.json"));print(*(r[k] for k in ("run_id","budget_seconds","arm","checker_policy","thread_id")))')
export PM_MAX_AGENTS=$(python3 -c 'import json;print(json.load(open("/log/resume.json")).get("agent_threads",3))')
export PM_NATIVE_SLOTS=$(python3 -c 'import json;print(json.load(open("/log/resume.json")).get("native_slots",4))')
read -r PM_HEAP_MAX_COUNT PM_HEAP_MAX_GIB PM_HEAP_MIN_REUSE < <(python3 -c 'import json;p=json.load(open("/log/resume.json")).get("heap_policy",{});print(p.get("max_count",3),p.get("max_gib",8),p.get("min_reuse",3))')
export PM_HEAP_MAX_COUNT PM_HEAP_MAX_GIB PM_HEAP_MIN_REUSE
export CAMPAIGN_ID CAMPAIGN_SECONDS PM_ARM PM_CHECKER_POLICY EXPECTED_THREAD
printf '#!/bin/sh\nexec /task/bin/native-gate "$PM_NATIVE_SLOTS" /bin/echo simulation\n' > /task/bin/isabelle
cat >/runtime/codex <<'MOCK'
#!/bin/bash
set -eu
if [[ "$1" == --version ]]; then echo simulation; exit 0; fi
[[ "$*" == *"resume $EXPECTED_THREAD"* ]] || exit 2
./pm tasks >/tmp/tasks.json
if [ "$PM_ARM" == proofmason ]; then PM_AGENT=main ./pm advise >/tmp/advice.json; fi
touch /tmp/verified
sleep 60
MOCK
chmod +x /runtime/codex
PM_RECONSTRUCT=0 bash /task/launch.sh &
pid=$!
for i in $(seq 1 90); do
    if [ -f /tmp/verified ] && [ -f /log/status.json ]; then break; fi
    kill -0 "$pid" || exit 1
    sleep 1
done
test -f /tmp/verified
kill -USR1 "$pid"
wait "$pid"
python3 - <<'PY'
from pathlib import Path
import json
load=lambda name:json.loads(Path(name).read_bytes())
cp=load('/log/resume.json')
final=load('/log/result.json')
assert final['status']=='paused' and final['invocations']==cp['invocations']+1, final['status']
assert final['consumed_seconds']==cp['consumed_seconds']
assert final['selected_targets']==cp['verified_targets']
assert load('/log/cutoff/selected.json')==load('/checkpoint/work/state/refine/selected.json')
assert load('/log/pending.json')['interrupted_tail_possible']
assert not any(load('/log/integrity.json')['session_diff'].values())
assert load('/log/integrity.json')['projection_ok']
print('offline resume + SIGUSR1',final['status'],final['selected_targets'],len(load('/tmp/tasks.json')),final['usage']['responses'])
if Path('/tmp/advice.json').exists():
    print(load('/tmp/advice.json'))
PY
SCRIPT
