"""Measure direct Goal imports that stay with an initial owner, before transfers."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

from regen.v5.offline_reuse.theory_replay import read_graph
from regen.v5.theory_plan import validate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan_dir", type=Path)
    parser.add_argument("runs", nargs="+", type=Path)
    parser.add_argument("--workers", type=int, nargs="+", required=True)
    args = parser.parse_args()
    if os.environ.get("PYTHONHASHSEED") != "0":
        parser.error("Use PYTHONHASHSEED=0 to match the campaign")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"work"))
    from board import plan

    manifest = json.loads((args.plan_dir/"manifest.json").read_bytes())
    raw = (args.plan_dir/"plan.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest["plan_sha256"]:
        raise ValueError("Plan changed")
    proposal = json.loads(raw)
    for run in args.runs:
        data = (run/"task/benchmark.json").read_bytes()
        if hashlib.sha256(data).hexdigest() != manifest["benchmark_sha256"]:
            raise ValueError("Benchmark changed")
        benchmark = json.loads(data)
        validate(benchmark, proposal)
        for count in args.workers:
            workers = ["main"]+[f"peer{i}" for i in range(1, count)]
            if count < 1:
                raise ValueError("Invalid worker count")
            mappings = {mode: plan(benchmark["contracts"], workers, groups)
                        for mode, groups in [("base", None), ("planned", proposal["theories"])]}
            graph = read_graph(run, benchmark)
            for mode, owner in mappings.items():
                edges = [(i,j) for i in owner for j in graph[i] if j in owner]
                split = sum(len({owner[i] for i in group["contract_ids"]}) > 1
                            for group in proposal["theories"])
                print(json.dumps(dict(run=run.name, workers=count, mode=mode,
                                      loads=Counter(owner.values()), split=split, edges=len(edges),
                                      internal=sum(owner[i] == owner[j] for i,j in edges))))


if __name__ == "__main__":
    main()
