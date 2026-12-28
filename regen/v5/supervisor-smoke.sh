#!/bin/bash
# Offline process double. No model calls, auth, or simulated proof credit.
set -euo pipefail
cd "$(dirname "$0")"
docker run -i --rm --network none --memory 1g -e PM_SMOKE_QUOTA="${PM_SMOKE_QUOTA-}" -e PM_SCHEDULER="${PM_SCHEDULER-baseline}" --cpus 1 -e PM_MAX_AGENTS="${PM_MAX_AGENTS-3}" -e PM_NATIVE_SLOTS="${PM_NATIVE_SLOTS-auto}" -v "$PWD:/src:ro" \
  sel4-public:tuned bash -se <<'SCRIPT'
mkdir -p /work/state/probe; cp /src/work/{*.py,*.ML,pm,probe,probe-server} /work/
cp -r /src/task /task
mkdir -p /internal /runtime /agent-home/.codex /log
cp -r /src/tooling /internal/tooling
echo '{"benchmark_id":"smoke","base_import":"Semantic_Base.Semantic_Root","contracts":[{"id":"c0001","name":"demo","context":[],"statement":"lemma demo: \"True\""}]}' >/task/benchmark.json
cat >/runtime/codex <<'SH'
#!/bin/bash
set -eu
if [[ $1 == --version ]]; then echo test; exit 0; fi
if (( PM_MAX_AGENTS == 1 )); then
    [[ "$*" == *"features.multi_agent=false"* && "$*" != *"agents.max_threads="* ]]
else
    [[ "$*" == *"agents.max_threads=$((PM_MAX_AGENTS-1)) "* ]]
fi
read -r header
[[ "$header" == "At most $PM_MAX_AGENTS agents including main "*"Shared Isabelle slots: $PM_NATIVE_SLOTS."* ]]
echo '{"type":"thread.started","thread_id":"test-thread"}'
if [[ ! -e /work/first ]]; then
    ./pm plan main >&2
    if [[ -n "$PM_SMOKE_QUOTA" ]]; then
        (flock -x 9
         touch /work/busy
         sleep 9
         touch /work/drained) 9>state/refine/build.lock &
        while [[ ! -e /work/busy ]]; do sleep .05; done
        echo '{"type":"turn.failed","error":{"code":"usage_limit_reached"}}'
        exit 1
    fi
    touch /work/first
    exit 1
fi
[[ "$*" == *"resume test-thread"* ]] || exit 2
./pm tasks main >&2
echo '{"type":"error","message":"Reconnecting..."}'
echo resumed >/work/resumed
exit 1
SH
chmod +x /runtime/codex
requested=$PM_NATIVE_SLOTS
export HARNESS_UID=19871 HARNESS_GID=19871 CAMPAIGN_SECONDS=90 CAMPAIGN_ID=pm-v5-smoke
# Substitute only the toolchain version query. No proof command uses this script.
printf '#!/bin/sh\nexec /task/bin/native-gate "$PM_NATIVE_SLOTS" /bin/echo smoke\n' >/task/bin/isabelle
bash /task/launch.sh
if [[ -n "$PM_SMOKE_QUOTA" ]]; then
    PYTHONPATH=/internal/tooling python3 - <<'CHECK'
import json
from pathlib import Path
from vero.isabelle.campaign_log import verify_archive
r=json.load(open('/log/result.json'))
assert r['status']=='quota_exhausted' and r['invocations']==1, r
d=json.load(open('/log/quota-drain.json'))
assert d['charged'] and d['elapsed_s']>0.5 and not d['pending'] and Path('/work/drained').exists(),d
assert not verify_archive(Path('/log')),verify_archive(Path('/log'))
print('quota drain passed',d)
CHECK
    exit 0
fi
test -e /work/resumed
export PM_NATIVE_SLOTS=$(cat /run/native-gate/capacity)
if [[ "$requested" == auto ]]; then test "$PM_NATIVE_SLOTS" = 1; fi
python3 - <<'PY'
import json
r=json.load(open('/log/result.json'))
print(r)
integrity=json.load(open('/log/integrity.json'))
assert not integrity["issues"] and not integrity["unidentified"],integrity
assert integrity["counts"]["gate_released"]==2
assert r['log_integrity']=='review' and r['usage']['unreported_usage_possible']
assert json.load(open('/log/integrity.json'))['projection_ok']
assert json.load(open('/log/reconciliation.json'))['invocations_scanned']==4
assert 'accounting.jsonl' in json.load(open('/log/archive.json'))
assert '/work/manager.py' in json.load(open('/log/environment-manifest.json'))['files']
assert '/work/heaps.py' in json.load(open('/log/environment-manifest.json'))['files']
manifest = json.load(open('/log/environment-manifest.json'))
assert not {'repository_ranking','knowledge_demand'}.intersection(manifest['config'])
assert not {'/work/knowledge_demand.py','/work/knowledge_graph.py'}.intersection(manifest['files'])
assert json.load(open('/log/usage-live.json'))['provisional']
usage=json.load(open('/log/usage-audit.json'))
assert not usage['usage_complete'] and len(usage['invocations'])==4
assert 'no_responses' in usage['issues']
events=list(map(json.loads,open('/log/accounting.jsonl')))
assert sum(x['kind']=='reconnect_boundary' for x in events)==3
assert r['status']=='agent_error' and r['invocations']==4 and not r['frozen_built_snapshot']
import sys
sys.path.insert(0,"/internal/tooling")
from pathlib import Path
from vero.isabelle.campaign_log import verify_archive
assert not verify_archive(Path("/log"))
Path("/log/accounting.jsonl").write_text("torn")
assert verify_archive(Path("/log"))==["accounting.jsonl"]
PY
# Simulate a later container with the previous session, metrics and immutable inputs.
mv /log /previous
mkdir /log
cp -r /previous/metrics /previous/events-*.jsonl /previous/toolchain.txt /log/
mkdir -p /agent-home/.codex/sessions/fixture
touch /agent-home/.codex/sessions/fixture/test-thread.jsonl
echo '{}' >/work/state/refine/selected.json
python3 - <<'PY'
import hashlib,json,pathlib,os
def digest(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()
json.dump(dict(agent_threads=int(os.environ["PM_MAX_AGENTS"]),native_slots=int(os.environ["PM_NATIVE_SLOTS"]),run_id="pm-v5-smoke", consumed_seconds=90, invocations=4,
               scheduling=dict(step_cache="1"),
               thread_id="test-thread", original_started_at=json.load(open("/previous/start.json"))["started_at"],
               selected_sha256=digest("/work/state/refine/selected.json"),
               board_sha256=digest("/work/state/refine/board.json"),
               benchmark_sha256=digest("/task/benchmark.json")),open("/log/resume.json","w"))
PY
export CODEX_HOME=/agent-home/.codex PYTHONPATH=/internal/tooling CAMPAIGN_SECONDS=98
if PM_STEP_CACHE=0 python3 -B /task/agent_harness_campaign.py 2>/tmp/policy-error; then exit 1; fi
grep -q 'Exact restore scheduling mismatch' /tmp/policy-error
echo '{"bad":true}' >/work/state/refine/selected.json
if python3 -B /task/agent_harness_campaign.py 2>/tmp/checkpoint-error; then exit 1; fi
grep -q 'Inconsistent campaign checkpoint' /tmp/checkpoint-error
test ! -e /log/events-0005.jsonl
echo '{}' >/work/state/refine/selected.json
python3 -B /task/agent_harness_campaign.py
python3 - <<'PY'
import json
r=json.load(open('/log/result.json'))
assert r['segment_budget_seconds']==8 and r['consumed_seconds']==90 and r['invocations']>=5,r
assert json.load(open('/log/environment-manifest.json'))['config']['step_cache']=='1'
rows=list(map(json.loads,open('/log/accounting.jsonl')))
assert any(x['kind']=='campaign_resumed' and x['thread_id']=='test-thread' for x in rows)
assert any(x['kind']=='invocation_started' and x['invocation_id'].endswith(':0005')
           and x['resume'] and x['previous_invocation'].endswith(':0004') for x in rows)
assert 'Reconnecting' in open('/log/events-0005.jsonl').read()
print("checkpoint rejection and cross-run resume passed")
PY
SCRIPT
