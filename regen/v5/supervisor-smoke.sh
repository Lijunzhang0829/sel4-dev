#!/bin/bash
# Offline process double. No model calls, auth, or simulated proof credit.
set -euo pipefail
cd "$(dirname "$0")"
docker run -i --rm --network none --memory 1g --cpus 1 -v "$PWD:/src:ro" \
  sel4-public:tuned bash -se <<'SCRIPT'
cp -r /src/work /work
cp -r /src/task /task
mkdir -p /internal /runtime /agent-home/.codex /log
cp -r /src/tooling /internal/tooling
echo '{"benchmark_id":"smoke","base_import":"Semantic_Base.Semantic_Root","contracts":[{"id":"c0001","name":"demo","context":[],"statement":"lemma demo: \"True\""}]}' >/task/benchmark.json
cat >/runtime/codex <<'SH'
#!/bin/bash
set -eu
if [[ $1 == --version ]]; then echo test; exit 0; fi
echo '{"type":"thread.started","thread_id":"test-thread"}'
if [[ ! -e /work/first ]]; then
    ./pm plan main >&2
    touch /work/first
    exit 1
fi
[[ "$*" == *"resume test-thread"* ]] || exit 2
./pm tasks main >&2
echo resumed >/work/resumed
exit 1
SH
chmod +x /runtime/codex
export HARNESS_UID=19871 HARNESS_GID=19871 CAMPAIGN_SECONDS=90 CAMPAIGN_ID=pm-v5-smoke
# Substitute only the toolchain version query. No proof command uses this script.
printf '#!/bin/sh\necho smoke\n' >/task/bin/isabelle
bash /task/launch.sh
test -e /work/resumed
python3 - <<'PY'
import json
r=json.load(open('/log/result.json'))
print(r)
assert r['status']=='agent_error' and r['invocations']==4 and not r['frozen_built_snapshot']
PY
SCRIPT
