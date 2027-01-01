set -eu
python3 -u - <<'PY'
import json
from pathlib import Path
import subprocess as sp
import time

x = Path('/baseline.jsonl').exists()
goal,proof = ('x0079','rfl') if x else ('map','Std.DHashMap.isEmpty_empty')
Path('p').write_text(proof)
tasks = [sp.Popen(['./pm','check',goal,'p'],stdout=sp.PIPE,text=True) for _ in range(5)]
peak = 0
deadline = time.monotonic()+240
while any(t.poll() is None for t in tasks):
    workers = {}
    for name in Path('/proc').glob('[0-9]*/comm'):
        try:
            args = (name.parent/'cmdline').read_bytes().split(bytes([0]))
            if args[0] == b'lean' and (b'--run' in args or b'-o' in args):
                parent = int((name.parent/'stat').read_text().split()[3])
                workers[name.parent] = parent
        except (FileNotFoundError, ProcessLookupError):
            pass
    # A scan can straddle the compiler -> Census handoff. Count live CLI owners.
    live = {proc.name:pid for proc,pid in workers.items() if proc.exists()}
    owners = {t.pid for t in tasks}
    count = len(owners.intersection(live.values()))
    if count > peak:
        print('live checker PID -> CLI PID',live)
    peak=max(peak,count)
    assert time.monotonic()<deadline
    time.sleep(.02)
print('peak Lean workers',peak)
assert peak==4
keys=[t.stdout.read().split()[0] for t in tasks if t.returncode==0]
assert len(keys)==5
print('PASS 5 cold checks')
jobs=[sp.Popen(['./pm','accept',k],stderr=sp.PIPE,text=True) for k in keys]
errors=[p.communicate(timeout=30)[1] for p in jobs]
assert sorted(p.returncode for p in jobs)==[0,1,1,1,1]
assert sum('selection changed' in err for err in errors)==4
assert list(json.loads(sp.check_output(['./pm','export'])))==[goal]
print('PASS 5 competing additions')
PY
