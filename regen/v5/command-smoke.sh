#!/bin/bash
set -euo pipefail
assets=$(realpath "$1")
cd "$(dirname "$0")"
docker run -i --rm --network none --cpus 3 --memory 24g \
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
# Check formal timeout, dependency isolation, retry and final cold validation.
export PM_NATIVE_SLOTS=1 PM_COMMAND_TIMEOUT=3 PM_RECOVERY_HEAP=0
cat >/task/benchmark.json <<'JSON'
{"benchmark_id":"formal-timeouts","base_import":"Semantic_Base.Semantic_Root","contracts":[
{"id":"c0001","name":"pm_first","context":[],"statement":"lemma pm_first: \"True\""},
{"id":"c0002","name":"pm_slow","context":[],"statement":"lemma pm_slow: \"True\""},
{"id":"c0003","name":"pm_blocked","context":[],"statement":"lemma pm_blocked: \"True\""},
{"id":"c0004","name":"pm_child","context":[],"statement":"lemma pm_child: \"True\""}]}
JSON
cat >batch <<'JSON'
{"c0001":{"proof":"by simp","aux":"","imports":[]},
 "c0002":{"proof":"by (tactic \\<open>(OS.Process.sleep (Time.fromSeconds 30); all_tac)\\<close>, simp)","aux":"","imports":[]},
 "c0003":{"proof":"by (rule pm_slow)","aux":"","imports":["c0002"]},
 "c0004":{"proof":"by (rule pm_child_helper)","aux":"","imports":["c0001"],
  "libraries":[{"arch":false,"aux":"lemma pm_child_helper: \"True\" by (rule pm_first)","imports":["c0001"]}]}}
JSON
python3 -u - <<'PY'
from pathlib import Path
import json, subprocess as sp, time
home=Path("state/refine")
def check(*args, expected):
    res=sp.run(["./pm",*args],text=True,capture_output=True,timeout=180)
    print(*args,res.returncode,res.stdout[-500:])
    if res.returncode!=expected:
        raise RuntimeError(res.stderr[-2000:])
    if args[0].startswith("check"):
        folder=home/'runs'/res.stdout.split()[0]
        data=json.loads((folder/'result.json').read_bytes())
        print(data['status'],data.get('verified'),data.get('command_timeouts'))
        return data

def partial(*route):
    r=check("check-batch","batch","--partial",*route,expected=3)
    assert r["verified"]==["c0001","c0004"] and r["unverified"]==["c0002","c0003"]
    assert r["timeout_stage"]=="command" and r["command_timeouts"][0]["target"]=="c0002"
    assert r["command_timeouts"][0]["command"]=="by" and "c0003" not in r["loaded"]
    return r["run"]

partial()
server=sp.Popen(["./pm","serve"])
try:
    deadline=time.monotonic()+70
    while not (home/'service.json').exists():
        assert server.poll() is None and time.monotonic()<deadline
        time.sleep(.25)
    service=json.loads((home/'service.json').read_bytes())
    run=partial("--resident")
    check("accept",run,"--partial",expected=0)
    assert set(json.loads((home/'selected.json').read_bytes()))=={"c0001","c0004"}
    assert check("check-batch","batch","--resident",expected=2)["status"]=="timeout"
    items=json.loads(Path('batch').read_bytes())
    # A never-accepted shared lemma must not block independent roots.
    isolated={k:dict(items[k]) for k in ['c0001','c0002']}
    isolated['c0002']['proof']='by simp'
    isolated['c0002']['libraries']=[dict(arch=False,imports=[],
        aux='lemma slow_lib: "True" '+items['c0002']['proof'])]
    Path('isolated').write_text(json.dumps(isolated))
    lib=check('check-batch','isolated','--resident','--partial',expected=3)
    assert lib['verified']==['c0001'] and lib['command_timeouts'][0]['theory'].startswith('Library_')
    isolated['c0002']['libraries'][0]['aux']='lemma invalid_lib: "False" by simp'
    Path('isolated').write_text(json.dumps(isolated))
    assert check('check-batch','isolated','--resident','--partial',expected=3)['verified']==['c0001']
    items["c0002"]["proof"]="by simp"
    Path('retry').write_text(json.dumps(items))
    row=check("check-batch","retry","--resident",expected=0)
    assert row["service"]==service["path"]
    check("accept",row["run"],expected=0)
    # Force the outer deadline while ML is busy. The real serve process must
    # reap the JVM and separate Poly/ML session and release the native slot.
    import os
    os.environ["PM_COMMAND_TIMEOUT"]="0"
    stuck=check("check-batch","batch","--resident","--timeout","2",expected=2)
    assert stuck["timeout_stage"]=="resident"
    server.wait(timeout=12)
    assert not (home/"service.json").exists()
finally:
    if (home/"service.json").exists():
        (Path(json.loads((home/"service.json").read_bytes())["path"])/'stop').touch()
    server.wait(timeout=15)
assert server.returncode==0
check('build',expected=0)
assert len(json.loads((home/"selected.json").read_bytes()))==4
print("Formal timeout, partial selection, retry and final build passed")
PY
SCRIPT
