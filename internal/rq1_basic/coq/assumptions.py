"""Collect the transitive assumptions of every generated theorem, after section closure."""
import json
from pathlib import Path
import sys
sys.path.insert(0,"/basic")
from coq_backend import compile_one,sources,validate_base
from contracts import plan

spec=json.loads(Path("/task/benchmark.json").read_text())
validate_base(spec)
batch=json.loads(Path("input.json").read_text())
ordered=plan(spec,batch)
for file,src in sources(spec,ordered).items():
    names=[g["name"] for g,_ in ordered if g["file"]==file]
    lines=[f"Print Assumptions {name}." for name in names]
    result=compile_one(file,src+"\n"+"\n".join(lines)+"\n",True)
    print(file,names)
    print(result)
    if "shiftl_ge0_if'" in result or "of_N_shiftr" in result:
        raise ValueError("inherited unresolved base lemma")
