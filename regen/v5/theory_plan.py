"""Initial Theory grouping on a frozen v5 benchmark, independent of worker count."""
import argparse
from collections import Counter
import hashlib
from itertools import combinations
import json
import math
from pathlib import Path
import re

from regen.planning.catalog import validate_context_openers
from regen.planning.schema import SCHEMA_VERSION, collect_upstream_theory_names, validate_draft


def payload(benchmark):
    """Project only the fixed interface, never proof text, ownership or run metadata."""
    rows = []
    for c in benchmark["contracts"]:
        if not re.fullmatch(r"c[0-9]{4,}", c["id"]) or not c["statement"].strip():
            raise ValueError("Invalid fixed contract")
        rows.append(dict(contract_id=c["id"], name=c["name"], exact_statement=c["statement"],
                         contract_owned_context=c["context"]))
    if not rows or len({r["contract_id"] for r in rows}) != len(rows):
        raise ValueError("Missing or duplicate contract IDs")
    validate_context_openers(rows)
    return {"contracts": rows}


def terms(text):
    # Preserve identifiers and add components common to snake_case and camelCase.
    items = set()
    for word in re.findall(r"[A-Za-z][A-Za-z_0-9]*", text):
        items.add(word.lower())
        items.update(re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", word).lower().split("_"))
    return {x for x in items if len(x) > 2} - {
        "lemma", "theorem", "corres", "and", "top", "longrightarrow", "forall", "exists"}


def validate(benchmark, proposal, upstream=()):
    data = payload(benchmark)
    reserved = collect_upstream_theory_names(data, base_import=benchmark["base_import"])
    check = validate_draft(data, proposal, upstream_theories=reserved.union(upstream),
                           require_complete=True)
    if not check["valid"]:
        raise ValueError(check["errors"])
    contexts = {r["contract_id"]: r["contract_owned_context"] for r in data["contracts"]}
    for theory in proposal["theories"]:
        if len({tuple(contexts[k]) for k in theory["contract_ids"]}) > 1:
            raise ValueError("Mixed declaration contexts")
        if theory.get("suggested_imports"):
            raise ValueError("Initial groups carry no proof assumptions")


DEFAULT_SIMILARITY = 0.65


def plan(benchmark, *, max_size=4, min_similarity=DEFAULT_SIMILARITY):
    """Bounded greedy groups. Each member must be similar to all earlier members."""
    if type(max_size) is not int or max_size < 1 or not 0 < min_similarity <= 1:
        raise ValueError("Invalid group bounds")
    payload(benchmark)
    specs = {c["id"]: c for c in benchmark["contracts"]}
    features = {i: terms(c["name"] + " " + c["statement"]) for i, c in specs.items()}
    freq = Counter(t for words in features.values() for t in words)
    weights = {t: math.log((len(specs)+1)/(n+1))**2 for t, n in freq.items()}

    def weight(words):
        return math.fsum(weights[t] for t in sorted(words))

    sizes = {i: weight(words) for i, words in features.items()}
    pairs = {}
    for i, j in combinations(sorted(specs), 2):
        if (specs[i]["context"] != specs[j]["context"] or
                specs[i]["name"] == specs[j]["name"] or not sizes[i]*sizes[j]):
            continue
        score = weight(features[i] & features[j]) / math.sqrt(sizes[i]*sizes[j])
        if score >= min_similarity:
            pairs[i, j] = score
    groups = {i: (i,) for i in specs}
    for i, j in sorted(pairs, key=lambda k: (-pairs[k], k)):
        left, right = groups[i], groups[j]
        if left == right or len(left)+len(right) > max_size:
            continue
        if all(tuple(sorted((a, b))) in pairs for a in left for b in right):
            merged = tuple(sorted(left+right))
            for k in merged:
                groups[k] = merged

    theories = []
    for ids in sorted(set(groups.values())):
        shared = set.intersection(*(features[i] for i in ids))
        common = sorted(shared, key=lambda t: (freq[t], t))[:4]
        label = re.sub('[^a-zA-Z0-9_]', '_', specs[ids[0]]["name"])[:44]
        reason = ("Shared terms include " + ", ".join(common) if len(ids) > 1 and common
                  else "Pairwise related declarations" if len(ids) > 1 else "Independent declaration")
        theories.append(dict(name=f"Plan_{ids[0]}_{label}", contract_ids=list(ids),
                             rationale=reason, suggested_imports=[]))
    proposal = dict(schema_version=SCHEMA_VERSION, theories=theories)
    validate(benchmark, proposal)
    return proposal


def stage_plan(task, directory):
    """Only stage a reproducible, input-bound proposal. Ignore all other artifacts."""
    manifest = json.loads((directory/"manifest.json").read_bytes())
    raw = (task/"benchmark.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest["benchmark_sha256"]:
        raise ValueError("Theory plan belongs to a different benchmark")
    expected = plan(json.loads(raw), max_size=manifest["max_size"],
                    min_similarity=manifest["min_similarity"])
    content = (json.dumps(expected, indent=2)+"\n").encode()
    if (hashlib.sha256(content).hexdigest() != manifest["plan_sha256"] or
            content != (directory/"plan.json").read_bytes()):
        raise ValueError("Theory plan differs from the fixed-input grouping")
    write_groups(task, content)


def stage_agent_plan(task, directory):
    """Import only an Agent's partition. Contexts remain local to each declaration."""
    from regen.management.recovery import read_bundle

    identity, packages, specs = read_bundle(directory/"bundle")
    summary = json.loads((directory/"plan-summary.json").read_bytes())
    bench = json.loads((task/"benchmark.json").read_bytes())
    rows = {r["source_id"]: r for r in bench["contracts"]}
    if (identity != summary["plan_id"] or summary["fixed_specs"] != len(rows)
            or rows.keys() != specs.keys() or not summary.get("planning")):
        raise ValueError("Agent plan identity or coverage mismatch")
    for key, row in rows.items():
        spec = specs[key]
        if (row["name"], row["statement"], row["context"]) != (
                spec["name"], spec["exact_statement"], spec["contract_owned_context"]):
            raise ValueError(f"Changed declaration {key}")
    groups = []
    for name, pkg in packages.items():
        if pkg["required_base_import"] != bench["base_import"]:
            raise ValueError("Changed base import")
        groups.append(dict(name=name, contract_ids=[rows[k]["id"] for k in pkg["contract_ids"]],
                           rationale="Agent grouping", suggested_imports=[]))
    data = payload(bench)
    proposal = dict(schema_version=SCHEMA_VERSION, theories=groups)
    reserved = collect_upstream_theory_names(data, base_import=bench["base_import"])
    check = validate_draft(data, proposal, upstream_theories=reserved, require_complete=True)
    if not check["valid"]:
        raise ValueError(check["errors"])
    write_groups(task, (json.dumps(proposal, indent=2)+"\n").encode())


def write_groups(task, content):
    (task/"theory-plan.json").write_bytes(content)
    with (task/"PROMPT.md").open("a") as f:
        f.write("\nInitial ownership uses /task/theory-plan.json. See planned_theory in ./pm tasks.\n"
                "Groups suggest related work only. Verify each goal independently and declare\n"
                "all imports explicitly. Use ./pm regroup WORKER TARGET GROUP --from OLD --reason WHY\n"
                "to revise your own open task's logical group without changing ownership.\n"
                " No group grants access to unproved facts.\n")


def preflight(benchmark, proposal, dataset, out, *, batch_size, jobs, threads, memory_mb):
    """Each draft imports only the frozen parent, so declaration batches are independent."""
    from concurrent.futures import ThreadPoolExecutor
    from regen.checker.check_executor import CURRENT_RESOURCES, NativeResources
    from regen.planning.workspace_preflight import native_checker
    from regen.preparation.checker_context import load_context

    if min(batch_size, jobs, threads, memory_mb) < 1:
        raise ValueError("Invalid preflight resource settings")
    ctx = load_context(dataset)
    if ctx["base_import"] != benchmark["base_import"]:
        raise ValueError("Wrong semantic base")
    data = payload(benchmark)
    upstream = collect_upstream_theory_names(data, checker_context=ctx)
    validate(benchmark, proposal, upstream)
    theories = proposal["theories"]

    def run(offset):
        part = dict(proposal, theories=theories[offset:offset+batch_size])
        check = native_checker(dataset, threads=threads)
        resources = NativeResources(1, threads, 1, cpus=threads, memory_mb=memory_mb)
        marker = CURRENT_RESOURCES.set(resources)
        folder = out/f"batch-{offset:04d}"
        try:
            receipt = check(data, part, folder)
        finally:
            CURRENT_RESOURCES.reset(marker)
            resources.close()
        (folder/"receipt.json").write_text(json.dumps(receipt, indent=2)+"\n")
        expected = {t["name"]+".thy" for t in part["theories"]}
        if not (receipt["valid"] and receipt["statements_only"] and not receipt["proved_contracts"]
                and expected <= receipt["source_sha256"].keys()
                and receipt["checker_context_id"] == ctx["checker_context_id"]):
            raise ValueError(f"Failed declaration preflight at {offset}")
        return dict(offset=offset, count=len(expected), proposal_sha256=receipt["proposal_sha256"],
                    log_sha256=receipt["log_sha256"])

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        batches = list(pool.map(run, range(0, len(theories), batch_size)))
    return dict(valid=True, statements_only=True, proved_contracts=0, batches=batches,
                checker_context_id=ctx["checker_context_id"], jobs=jobs, threads=threads,
                memory_mb=memory_mb, theories=len(theories), specs=len(data["contracts"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("benchmark", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--max-size", type=int, default=4)
    parser.add_argument("--min-similarity", type=float, default=DEFAULT_SIMILARITY)
    parser.add_argument("--preflight-dataset", type=Path)
    parser.add_argument("--batch-size", type=int, default=12)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--memory-mb", type=int, default=10240)
    args = parser.parse_args()
    raw = args.benchmark.read_bytes()
    benchmark = json.loads(raw)
    proposal = plan(benchmark, max_size=args.max_size, min_similarity=args.min_similarity)
    out = args.output
    out.mkdir(parents=True, exist_ok=False)
    path = out/"plan.json"
    path.write_text(json.dumps(proposal, indent=2)+"\n")
    manifest = dict(benchmark_sha256=hashlib.sha256(raw).hexdigest(),
                    plan_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                    max_size=args.max_size, min_similarity=args.min_similarity,
                    theories=len(proposal["theories"]), specs=len(benchmark["contracts"]))
    (out/"manifest.json").write_text(json.dumps(manifest, indent=2)+"\n")
    print(manifest, flush=True)
    if args.preflight_dataset:
        receipt = preflight(benchmark, proposal, args.preflight_dataset, out.resolve(),
                            batch_size=args.batch_size, jobs=args.jobs, threads=args.threads,
                            memory_mb=args.memory_mb)
        receipt.update(manifest)
        (out/"receipt.json").write_text(json.dumps(receipt, indent=2)+"\n")
        print("Isabelle declaration preflight passed")


if __name__ == "__main__":
    main()
