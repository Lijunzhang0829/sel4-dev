#!/bin/bash
set -euo pipefail
assets=$(realpath "$1")
cd "$(dirname "$0")"
docker run -i --rm --network none --cpus 3 --memory 21g --memory-swap 21g \
  -v "$PWD:/src:ro" -v "$(realpath "$assets/isabelle"):/workspace/verification/isabelle:ro" \
  -v "$(realpath "$assets/l4v"):/sel4-project/verification/l4v:ro" \
  -v "$(realpath "$assets/semantic-base"):/semantic-base:ro" \
  -v "$assets/heaps:/parent-heaps:ro" sel4-public:tuned bash -se <<'SCRIPT'
cp -r /src/work /work
cp -r /src/task /task
cd /work
mkdir -p /run/native-gate /agent-home/.isabelle/etc
sed -n '/^ML_OPTIONS=/,/^ISABELLE_HEAPS_SYSTEM=/p' /task/launch.sh >/agent-home/.isabelle/etc/settings
export PATH="/task/bin:$PATH" L4V_ARCH=ARM
export PM_AGENT=smoke PM_ATTEMPT=smoke-1
cat >/task/benchmark.json <<'JSON'
{"benchmark_id":"smoke","base_import":"Semantic_Base.Semantic_Root","contracts":[
{"id":"c0001","name":"pm_provider","context":["context begin interpretation Arch ."],"statement":"lemma pm_provider: \"True\""},
{"id":"c0002","name":"pm_consumer","context":["context begin interpretation Arch ."],"statement":"lemma pm_consumer: \"True\""}]}
JSON
./pm plan producer consumer
export PM_NATIVE_SLOTS=1 PM_SCHEDULER=adaptive
echo 'by simp' >proof
echo 'lemma pm_aux: "True" by simp' >helper
./pm library helper --arch >lib
./pm check c0001 proof --library lib | tee source
./pm accept "$(head -c32 source)"
./pm build --save-recovery | tee saved
snap=$(head -c32 saved)
test -s "state/refine/runs/$snap/recovery.json" || { tail -30 "state/refine/runs/$snap/diagnostic.log"; exit 1; }
# Simulate a staged host-side hardlink, including the two container paths.
python3 - "$snap" <<'OBJECT'
from pathlib import Path
import json,os,sys
run=Path('state/refine/runs')/sys.argv[1]
image,=(run/'heap').glob('*/PM_Warm')
digest=json.loads((run/'recovery.json').read_bytes())['heap_sha256']
obj=Path('/log/heap-objects')/digest
obj.parent.mkdir(parents=True)
assert not image.stat().st_mode & 0o222
os.link(image,obj)
assert obj.samefile(image)
image.unlink()
image.symlink_to(os.path.relpath(obj,image.parent))
OBJECT
./pm serve --checkpoint "$snap" >service.log &
pid=$!
for i in $(seq 1 160); do
    [ ! -f state/refine/service.json ] || break
    kill -0 "$pid" || exit 1
    sleep 1
done
trap 'tail -30 state/refine/services/*/diagnostic.log' ERR
echo 'by (rule pm_provider)' >use
./pm check c0002 use --dep c0001 --resident --timeout 240 | tee result
touch "$(head -1 service.log)/stop"
wait "$pid"
./pm accept "$(head -c32 result)"
python3 - <<'PY'
import json
r=json.load(open('state/refine/runs/'+open('result').read(32)+'/result.json'))
print('loading',r['loaded'])
assert r['loaded']==['c0002']
assert r['heap_reused']==['c0001']
saved='state/refine/runs/'+open('saved').read(32)
assert json.load(open(saved+'/heap-stats.json'))['hits']==1
print('heap bytes',json.load(open(saved+'/recovery.json'))['heap_bytes'])
PY
mkdir -p /log
PYTHONPATH=/src/tooling python3 - <<'MAKE'
import json
from pathlib import Path
from vero.isabelle.campaign_log import recovery_index,sha
h=Path('/work/state/refine')
data=dict(verified_targets=2,invocations=1,consumed_seconds=30,recovery=recovery_index(h),
          benchmark_sha256=sha(Path('/task/benchmark.json')),
          board_sha256=sha(h/'board.json'),selected_sha256=sha(h/'selected.json'))
assert len(data['recovery']['heaps'])==len(data['recovery']['objects'])==1
assert any(e['event_type']=='heap_verified' and e['storage']=='local_object'
           for e in map(json.loads,(h.parent/'timeline.jsonl').open()))
Path('/log/resume.json').write_text(json.dumps(data))
MAKE
for mode in delta corrupt; do
    if [ "$mode" = corrupt ]; then
        # Damage a private duplicate only.
        obj=$(readlink -f state/refine/runs/"$snap"/heap/*/PM_Warm)
        cp "$obj" "$obj.bad"
        printf tamper >>"$obj.bad"
        mv "$obj.bad" "$obj"
    fi
    python3 -B /src/prewarm/load.py >"$mode.json" &
    pid=$!
    for i in $(seq 1 240); do
        [ ! -s "$mode.json" ] || break
        kill -0 "$pid" || { wait "$pid"; exit 1; }
        sleep 1
    done
    cat "$mode.json"
    python3 - "$mode" <<'VERIFY'
import json,sys
r=json.load(open(sys.argv[1]+'.json'))
assert r['targets']==2 and r['libraries']==1
assert (r['pinned'],r['rechecked'])==((1,1) if sys.argv[1]=='delta' else (0,2))
assert bool(r['heap'])==(sys.argv[1]=='delta')
open('state/refine/services/'+r['resident']+'/stop','w').close()
VERIFY
    wait "$pid"
done
SCRIPT
