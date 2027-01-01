"""Elaborate all declarations at their original positions. Abort leaves no promises."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import sys
sys.path.insert(0,"/basic")
from coq_backend import TASK, validate_base, compile_one, sha

spec=json.loads(Path("/task/benchmark.json").read_text())
validate_base(spec)
goals={g["id"]:g for g in spec["contracts"]}

def test(file):
    p=TASK/file
    assert sha(p)==spec["templates"][file]
    ids=[]
    def statement(m):
        g=goals[m[1]]
        assert g["file"]==file
        ids.append(g["id"])
        return g["statement"]+"\nAbort.\n"
    src=re.sub(r"\(\* PM:(s\d+) \*\)",statement,p.read_text())
    try:
        compile_one(file,src,False)
    except ValueError as exc:
        print("FAIL",file,str(exc)[:600],flush=True)
        return []
    print("OK",file,*ids,flush=True)
    return ids

with ThreadPoolExecutor(max_workers=2) as pool:
    checked=sum(pool.map(test,sorted(spec["templates"])),[])
assert sorted(checked)==sorted(goals)
print("CENSUS_OK",len(checked))
