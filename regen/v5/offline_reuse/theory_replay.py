"""Score a frozen initial plan on independent archived Theory graphs."""
import argparse
from collections import defaultdict
from graphlib import TopologicalSorter
import hashlib
import json
from pathlib import Path
import random
import re

from regen.v5.theory_layout import refine
from regen.v5.theory_plan import validate


def read_graph(run, benchmark):
    """Read generated headers only. Keep library nodes and all library imports."""
    repo = run/"log/cutoff/repo"
    result = json.loads((run/"log/result.json").read_bytes())
    if result["validation_status"] != "passed" or result["built_targets"] != len(benchmark["contracts"]):
        raise ValueError("Expected a complete validated archive")
    files = json.loads((repo.parent/"manifest.json").read_bytes())["files"]
    if {p.name for p in repo.glob("*.thy")} != {n for n in files if n.endswith(".thy")}:
        raise ValueError("Theory file set changed")
    graph = {}
    for f in sorted(repo.glob("*.thy")):
        raw = f.read_bytes()
        if hashlib.sha256(raw).hexdigest() != files[f.name]:
            raise ValueError(f"Changed archive source {f.name}")
        header, sep, _ = raw.decode().partition("\nbegin\n")
        fields = header.split()
        if not sep or fields[:4] != ["theory", f.stem, "imports", '"'+benchmark["base_import"]+'"']:
            raise ValueError(f"Unexpected v5 header {f.name}")
        for name in [f.stem, *fields[4:]]:
            if not re.fullmatch(r"Goal_c[0-9]{4,}|Library_[0-9a-f]{64}", name):
                raise ValueError(f"Unknown import {name}")
        graph[f.stem.removeprefix("Goal_")] = {n.removeprefix("Goal_") for n in fields[4:]}
    if {i for i in graph if i.startswith("c")} != {r["id"] for r in benchmark["contracts"]}:
        raise ValueError("Archive goal mismatch")
    return graph


def shuffled(groups, specs, seed):
    """Match group sizes, contexts and short-name constraints without using imports."""
    buckets = defaultdict(list)
    for r in specs:
        buckets[tuple(r["context"])].append(r["id"])
    names = {r["id"]: r["name"] for r in specs}
    rng = random.Random(seed)
    for _ in range(100):
        mapping = {}
        for ids in buckets.values():
            mapping.update(zip(ids, rng.sample(ids, len(ids))))
        control = [[mapping[i] for i in g] for g in groups]
        if all(len({names[i] for i in g}) == len(g) for g in control):
            return control
    raise ValueError("Cannot produce matched control")


def score(groups, graph, budget):
    libs = [[i] for i in graph if i.startswith("Library_")]
    layout = refine(groups+libs, graph, budget)
    owner = {i: k for k, g in layout["groups"].items() for i in g}
    stats = dict(goal_files=len(layout["groups"])-len(libs),
                 local_edges=sum(owner[i] == owner[j] for i in graph for j in graph[i]),
                 file_edges=sum(map(len, layout["imports"].values())),
                 serial_path=layout["serial_path"], total_extra=layout["total_extra"],
                 max_extra=layout["max_extra"], raw_cycle=layout["proposed"] is None)
    return stats, layout


def render_groups(run, benchmark, layout, destination):
    """Offline replay only. Preserve complete command bodies and declaration scopes."""
    repo = run/"log/cutoff/repo"
    groups, imports = layout["groups"], layout["imports"]

    def source(i):
        return i if i.startswith("Library_") else "Goal_"+i

    def name(key):
        return "Bundle_"+key if len(groups[key]) > 1 else source(key)

    destination.mkdir()
    for key, ids in groups.items():
        body = []
        for i in ids:
            raw = (repo/(source(i)+".thy")).read_bytes()
            _, sep, text = raw.partition(b"\nbegin\n")
            if not sep or not text.endswith(b"\nend\n"):
                raise ValueError(f"Invalid Theory boundary in {i}")
            body.append(text[:-5])
        header = [f"theory {name(key)}", 'imports "'+benchmark["base_import"]+'"']
        header.extend("  "+name(dep) for dep in imports[key])
        text = "\n".join(header).encode()+b"\nbegin\n"+b"\n".join(body)+b"\nend\n"
        (destination/(name(key)+".thy")).write_bytes(text)
    roots = [name(k) for k in TopologicalSorter(imports).static_order()]
    (destination/"ROOT").write_text("session Refine_Proofs = Semantic_Base +\n"
                                    "  options [quick_and_dirty = false]\n  theories\n    "
                                    + "\n    ".join(roots)+"\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan_dir", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("runs", type=Path, nargs="+")
    parser.add_argument("--controls", type=int, default=3)
    parser.add_argument("--render", choices=["strict", "bounded", "acyclic"],
                        help="Emit offline candidate files. No verification credit.")
    args = parser.parse_args()
    manifest = json.loads((args.plan_dir/"manifest.json").read_bytes())
    raw = (args.plan_dir/"plan.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest["plan_sha256"]:
        raise ValueError("Plan changed")
    plan = json.loads(raw)
    groups = [t["contract_ids"] for t in plan["theories"]]
    args.output.mkdir(parents=True, exist_ok=False)
    for run in args.runs:
        data = (run/"task/benchmark.json").read_bytes()
        if hashlib.sha256(data).hexdigest() != manifest["benchmark_sha256"]:
            raise ValueError("Benchmark changed")
        benchmark = json.loads(data)
        validate(benchmark, plan)
        specs = benchmark["contracts"]
        controls = [shuffled(groups, specs, n) for n in range(args.controls)]
        graph = read_graph(run, benchmark)
        results = {}
        cases = [("singleton", [[s["id"]] for s in specs], 0),
                 ("strict", groups, 0), ("bounded", groups, 4), ("acyclic", groups, None)]
        cases += [(f"control_{i}", g, 4) for i, g in enumerate(controls)]
        for name, partition, budget in cases:
            stats, layout = score(partition, graph, budget)
            print(run.name.split("-")[0], name, stats, flush=True)
            if args.render == name:
                render_groups(run, benchmark, layout, args.output/run.name)
            results[name] = dict(stats=stats, context_budget=budget, layout=layout)
        (args.output/(run.name+".json")).write_text(json.dumps(
            dict(manifest=manifest, results=results), indent=2)+"\n")


if __name__ == "__main__":
    main()
