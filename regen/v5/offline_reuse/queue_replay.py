"""Fixed-arrival pressure test. Inline work only, never an extra queue request."""
from collections import defaultdict
from pathlib import Path
from argparse import ArgumentParser
import json
from score import parse, read, stats


def trace(run):
    seen, starts, finished = {}, {}, set()
    lanes = defaultdict(list)
    for e in map(json.loads, (run / 'log/timeline.jsonl').read_bytes().splitlines()):
        op = e["event_type"]
        if op not in ("probe_queued", "probe_acquired", "probe_finished"):
            continue
        rid = e["probe_id"]
        t = e["monotonic_ns"]
        if op == "probe_queued":
            seen[rid] = t
        elif op == "probe_acquired":
            starts[rid] = t
        else:
            if rid in finished or not seen[rid] <= starts[rid] <= t:
                raise ValueError("Noncausal or duplicate record")
            finished.add(rid)
            lanes[e["lane"]].append((starts[rid],t,rid))
    if finished != set(seen) or set(starts) != finished:
        raise ValueError("Incomplete native trace")
    for intervals in lanes.values():
        intervals.sort()
    return lanes


def simulate(lanes,extra):
    # The recorded arrival order, admission floor and service durations stay fixed.
    delays = []
    count = 0
    for intervals in lanes.values():
        clock = 0
        last = 0
        for start,end,rid in intervals:
            if start < last:
                raise ValueError("Overlapping intervals in a serial lane")
            delay = max(0,clock-start)
            delays.append(delay)
            clock = end + delay + extra.get(rid,0)*1000
            last = end
            count += rid in extra
    if count != len(extra):
        raise ValueError("Unknown request")
    return dict(n=len(delays),extra_work=stats(list(extra.values())),
                delayed=sum(d>0 for d in delays),over_100ms=sum(d>100_000_000 for d in delays),
                max_delay_s=round(max(delays)/1e9,5),extra_wait_total_s=round(sum(delays)/1e9,5))


def experiment(lanes, rows, engines):
    # Use only natural stopping points. Cut samples were never separate requests.
    ids = [r for r in rows if r["kind"] == "partial"]
    subset = [r for r in ids if all(data[r["id"]]["status"] == "ok" and
              data[r["id"]]["visible"] > 0 for data in engines.values())]
    result = dict(partials=len(ids), matched_visible=len(subset), by_engine={})
    for name,data in engines.items():
        variants = defaultdict(dict)
        for row in subset:
            r = data[row["id"]]
            rid = row["probe"]
            variants["full"][rid] = r["total_us"]
            top = r["cost"][min(3,r["visible"])]
            variants["top3"][rid] = top
            if row["prior_in_closure"]:
                variants["top3_if_prior"][rid] = top
            variants["top3_ideal_100ms_limit"][rid] = min(100000,top)
        result["by_engine"][name] = {k:simulate(lanes, extra) for k,extra in variants.items()}
    return result


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    for field in ("run","work","out"):
        cli.add_argument(field,type=Path)
    args = cli.parse_args()
    rows = read(args.work/"inputs/index.json")["rows"]
    engines = {name:parse(sorted(args.work.glob(p+"[0-9]*.log")))[0]
               for name,p in [("commands","result"),("methods","fast")]}
    result = experiment(trace(args.run),rows,engines)
    (args.out/"queue.json").write_text(json.dumps(result,indent=2,sort_keys=True)+"\n")
