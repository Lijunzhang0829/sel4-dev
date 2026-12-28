"""Replay a continuous proof-only trace against independent native Probe processes."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor


def run_lane(mode):
    root = Path("state/probe")
    samples = Path("/samples")
    rows = []
    start_ram = int(Path("/sys/fs/cgroup/memory.current").read_text())
    with (root/"server.log").open("rb") as log:
        log.seek(0,2)
        for path in sorted(samples.glob("*.request")):
            data = path.read_bytes()
            rid = data[:32]
            flag = data[32:33].upper()
            assert flag in (b"S", b"W", b"L")
            pending = root/"pending.input"
            pending.write_bytes(rid + (flag.lower() if mode == "on" else flag) + data[33:])
            start = time.monotonic()
            pending.rename(root/"request")
            lines, steps, prefix = [], {}, None
            while True:
                line = log.readline()
                if not line:
                    if time.monotonic()-start > 175:
                        raise TimeoutError(rid)
                    time.sleep(.004)
                    continue
                if not line.endswith(b"\n"):
                    log.seek(-len(line),1)
                    time.sleep(.004)
                    continue
                fields = line.split()
                if len(fields)>=2 and fields[1]==rid and fields[0].startswith(b"PROBE_"):
                    if fields[0] == b"PROBE_DONE":
                        break
                    if fields[0] == b"PROBE_STEP":
                        steps[fields[2].decode()] = int(fields[3])
                    if fields[0] == b"PROBE_BODY":
                        prefix = float(fields[2])
                else:
                    lines.append(line)
            out = b"".join(lines)
            status = ("timeout" if b"PROBE_ERROR Timeout" in out else "error" if b"PROBE_ERROR" in out
                      else "finished" if b"PROBE_FINISHED" in out else "partial")
            rows.append(dict(id=rid.decode(), seconds=time.monotonic()-start, prefix=prefix,
                             diagnostic=hashlib.sha256(out).hexdigest(), status=status, **steps))
    print(json.dumps(dict(rows=rows, start_bytes=start_ram,
                          peak_bytes=int(Path("/sys/fs/cgroup/memory.peak").read_text()))))


def summary(report):
    groups = {}
    pairs = list(zip(report["off"]["rows"], report["on"]["rows"]))
    for label, subset in (("all", pairs), ("hits", [(a,b) for a,b in pairs if b.get("resumed")]),
                          ("misses", [(a,b) for a,b in pairs if not b.get("resumed")])):
        groups[label] = dict(requests=len(subset),
                             off_seconds=sum(a["seconds"] for a,b in subset),
                             on_seconds=sum(b["seconds"] for a,b in subset),
                             slower_over_30ms=sum(b["seconds"] > a["seconds"]+.03 for a,b in subset))
    return groups


def measure(assets, run, limit, out):
    if limit < 1:
        raise ValueError("Expected a positive request count")
    with tempfile.TemporaryDirectory() as tmp:
        generation = None
        count = 0
        state = (run/"work/state").resolve()
        with (run/"log/timeline.jsonl").open() as stream:
            for e in map(json.loads, stream):
                if (e["event_type"] != "probe_finished" or e.get("probe_purpose") != "proof"
                        or not e.get("body_started") or e["lane"] != "probe"):
                    continue
                generation = generation or e["checker_id"]
                if e["checker_id"] != generation:
                    break
                path = (state/e["lane"]/e["probe_id"]/"input").resolve()
                if not path.is_relative_to(state):
                    raise ValueError(path)
                data = path.read_bytes()
                *prefix, body = data[34:].decode().split(chr(1))
                request = json.dumps([chr(data[33]),prefix,body],sort_keys=True,ensure_ascii=False)
                if data[:32].decode() != e["probe_id"] or hashlib.sha256(request.encode()).hexdigest() != e["request_hash"]:
                    raise ValueError("Archived request changed: "+e["probe_id"])
                (Path(tmp)/f"{count:06}.request").write_bytes(data)
                count += 1
                if count == limit:
                    break
        if not count:
            raise ValueError("No archived proof requests")
        def lane(mode):
            cmd = ["bash",str(Path(__file__).with_name("step-cache-smoke.sh")),str(assets),tmp,mode]
            result = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, check=True)
            return json.loads(result.stdout.strip().splitlines()[-1])
        with ThreadPoolExecutor(2) as pool:
            off, on = pool.map(lane, ("off","on"))
    assert len(off["rows"]) == len(on["rows"]) == count
    pairs = list(zip(off["rows"],on["rows"]))
    assert all(a["id"]==b["id"] for a,b in pairs)
    diff = {k:[a["id"] for a,b in pairs if a[k]!=b[k]] for k in ("status","diagnostic")}
    report = dict(generation=generation, count=count, differences=diff, off=off, on=on)
    report["summary"] = summary(report)
    out.write_text(json.dumps(report,indent=2)+"\n")
    print(count, diff, report["summary"])
    for group in (off,on):
        print(sum(e["seconds"] for e in group["rows"]),group["peak_bytes"],
              sum(bool(e.get("resumed")) for e in group["rows"]))
    if diff["status"] or diff["diagnostic"]:
        raise SystemExit("Divergence: inspect replay before enabling")


if __name__=="__main__":
    import sys
    if sys.argv[1:2] == ["--lane"]:
        run_lane(sys.argv[2])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("assets",type=Path)
        parser.add_argument("run",type=Path)
        parser.add_argument("out",type=Path)
        parser.add_argument("--limit",type=int,default=100)
        args=parser.parse_args()
        measure(args.assets, args.run, args.limit, args.out)
