#!/bin/bash
# Real Isabelle, isolated network, scripted model process and no credentials.
set -euo pipefail
assets=$(realpath "$1")
cache=()
if [[ -n "${2:-}" ]]; then cache=(-v "$(realpath "$2"):/foundation-cache:ro"); fi
cd "$(dirname "$0")"
image=$(docker image inspect sel4-public:tuned --format '{{.Id}}')
docker run -i --rm --pull=never --network none --cpus 4 --memory 30g --memory-swap 30g \
    -v "$PWD:/src:ro" -v "$(realpath "$assets/isabelle"):/workspace/verification/isabelle:ro" \
    -v "$(realpath "$assets/l4v"):/sel4-project/verification/l4v:ro" \
    -v "$(realpath "$assets/semantic-base"):/semantic-base:ro" \
    -v "$assets/heaps:/parent-heaps:ro" "${cache[@]}" -e PM_IMAGE_DIGEST="$image" "$image" bash -se <<'IN_CONTAINER'
mkdir -p /runtime /agent-home/.codex /internal /log
cp -r /src/task /task
cp -r /src/work /work
cp -r /src/tooling /internal/tooling
echo '{"benchmark_id":"supervised-build","base_import":"Semantic_Base.Semantic_Root","contracts":[{"id":"c0001","name":"pm_demo","context":[],"statement":"lemma pm_demo: \"True\""}]}' >/task/benchmark.json
cat > /runtime/codex <<'AGENT'
#!/bin/bash
set -eu
if [[ $1 == --version ]]; then echo test; exit 0; fi
echo '{"type":"thread.started","thread_id":"test-thread"}'
if [[ -e first ]]; then exit 1; fi
touch first
export PM_AGENT=main
./pm plan main >&2
./pm build --periodic >&2
./pm find --fact pm_nonexistent_smoke_457 --target c0001 > miss1
PM_AGENT=peer ./pm find --fact pm_nonexistent_smoke_457 --target c0001 > miss2
echo '{"c0001":{"aux":"","proof":"by simp","imports":[]}}' > candidate.json
./pm submit candidate.json --auto >&2
for i in $(seq 1 90); do
    ./pm worker --once --floor-gib 0 >&2
    if grep -qs c0001 state/refine/selected.json; then exit 0; fi
    sleep 1
done
exit 1
AGENT
chmod +x /runtime/codex
export CAMPAIGN_SECONDS=240 CAMPAIGN_ID=pm-test-validation HARNESS_UID=19871 HARNESS_GID=19871
export PM_FINAL_VALIDATION_SECONDS=180 PM_NATIVE_SLOTS=2 PM_REVISION=test
bash /task/launch.sh || { tail -30 /log/stderr-0001.log; exit 1; }
PYTHONPATH=/internal/tooling:/src python3 -B - <<'CHECK'
from campaign_profile import summarize
from vero.isabelle.campaign_log import verify_archive
from pathlib import Path
import json
l=Path('/log')
r=json.loads((l/'result.json').read_bytes())
print({k:r.get(k) for k in ['status','selected_targets','generation_seconds','validation_seconds','end_to_end_seconds']})
if r['status']!='full_submission_ready_for_audit':
    for path in (l/'stderr-0001.log',l/'validation.log'):
        if path.exists():print(path.read_text()[-1400:])
assert r['validation_status']=='passed' and r['built_targets']==r['selected_targets']==1
assert r['end_to_end_seconds']>=r['generation_seconds']+r['validation_seconds']-.01
assert r['consumed_total_seconds']<=r['generation_seconds']+1
assert not verify_archive(l),verify_archive(l)
events=list(map(json.loads,(l/'timeline.jsonl').read_bytes().splitlines()))
assert sum(e['event_type']=='build_admitted' for e in events)==1
assert any(e['event_type']=='build_deferred' and e['reason']=='periodic_disabled' for e in events)
assert any(e['event_type']=='build_published' and e['agent_id']=='validator' for e in events)
assert any(e['event_type']=='checker_route' and e['route']=='resident' for e in events)
first, second = [json.loads(Path('/work',n).read_bytes())['results'][0] for n in ('miss1','miss2')]
assert second['negative_cache']=='hit' and second['source_probe_id']==first['probe_id']
profile = summarize(Path('/'))
assert profile['measurements']['negative_cache_hit']==profile['measurements']['negative_cache_stored']==1
assert profile['seconds']==r['generation_seconds'] and profile['final_built_targets']==1
assert not profile['measurements']['successful_cold_builds']
# Even an internally rehashed archive must link validation to the very same Build.
from vero.isabelle.campaign_log import sha
proof = json.loads((l/'validation.json').read_bytes())
proof['native_run_id'] = 'a'*32
(l/'validation.json').write_text(json.dumps(proof))
index = json.loads((l/'archive.json').read_bytes())
index['validation.json'] = sha(l/'validation.json')
(l/'archive.json').write_text(json.dumps(index))
assert 'validation-snapshot' in verify_archive(l)
print('Supervised final validation passed')
CHECK
IN_CONTAINER
