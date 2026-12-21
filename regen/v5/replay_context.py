"""Replay verified dependency sets offline. Model estimates are not Isabelle timings."""
import argparse
from collections import Counter
import json
from pathlib import Path
import random
import graphlib
from .work import routing


def read(path):
    return json.loads(path.read_bytes())


def trace(root):
    events = []
    with (root/"log/timeline.jsonl").open() as stream:
        for line in stream:
            event = json.loads(line)
            if event["event_type"]=="container_restarted":
                events.clear()
            elif event["event_type"]=="native_finished" and event["operation"] in ("check","check-batch"):
                events.append(event)
    requests = []
    for event in events:
        folder = root/"work/state/refine/runs"/event["native_run_id"]
        receipt = read(folder/"result.json")
        manifest = read(folder/"manifest.json")
        if receipt["run"]!=event["native_run_id"] or receipt["status"]!=event["status"]:
            raise ValueError("Mismatched run")
        ordered, roots = receipt["ids"], receipt["roots"]
        versions = routing.versions(ordered,manifest["inputs"])
        requests.append(dict(run=receipt["run"],roots=roots,versions=versions,
                             imports={k:v["imports"] for k,v in manifest["inputs"].items()},
                             observed=sorted(set(receipt["loaded"])-set(roots)),
                             passed=receipt["status"]=="passed",seconds=receipt["theory_seconds"]))
    return requests


def simulate(requests, count, policy, warm=None, seed=0):
    if count < 1:
        raise ValueError("Need at least one checker")
    states = [dict(versions=dict(warm or {}),seconds={},until=0) for _ in range(count)]
    rng = random.Random(seed)
    misses = Counter()
    evidence = []
    # FIFO release order. Do not reveal future proof costs to the router.
    for n,row in enumerate(requests):
        versions,roots = row["versions"],row["roots"]
        pred = [routing.prediction(s,versions,roots,0) for s in states]
        if policy=="round-robin":
            i = n%count
        elif policy=="random":
            i = rng.randrange(count)
        elif policy in ("shortest","affinity","finish","cold"):
            key = dict(shortest="wait_s",affinity="load_s",finish="score",cold="wait_s")[policy]
            i = min(range(count),key=lambda j:(pred[j][key],pred[j]["wait_s"],j))
        else:
            raise ValueError(policy)
        state = states[i]
        missing = pred[i]["misses"]
        misses.update(missing)
        evidence.append(dict(run=row["run"],lane=i+1,roots=roots,misses=missing))
        state["until"] += pred[i]["load_s"]+sum(state["seconds"].get(k,10) for k in roots)
        state["seconds"].update(row["seconds"])
        if policy!="cold":
            routing.update(state,versions,roots,row["imports"],missing,row["passed"])
    return dict(policy=policy,checkers=count,loads=sum(misses.values()),unique=len(misses),
                per_run=evidence)


def recommend(requests):
    consumers = Counter()
    for r in requests:
        consumers.update(set(r["versions"])-set(r["roots"]))
    return consumers.most_common(12)


if __name__=="__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root",type=Path)
    cli.add_argument("--checkers",type=int,nargs="+",default=[1,2])
    cli.add_argument("--seed",type=int,default=0)
    cli.add_argument("--warm-selection",type=Path)
    opts = cli.parse_args()
    data = trace(opts.root)
    results = [simulate(data,n,p,seed=opts.seed) for n in opts.checkers
               for p in ("cold","round-robin","random","shortest","affinity","finish")]
    if opts.warm_selection:
        entries = read(opts.warm_selection)
        order = list(graphlib.TopologicalSorter({k:v["imports"] for k,v in entries.items()}).static_order())
        warm = routing.versions(order,entries)
        results.append(dict(simulate(data,1,"finish",warm),policy="ideal-warm-bound"))
    print(json.dumps(dict(observed=sum(len(r["observed"]) for r in data),requests=len(data),
                          providers=recommend(data),simulation=results),indent=2))
