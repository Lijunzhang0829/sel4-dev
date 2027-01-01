"""Cross-check method receipts against Basic's selection, build and archived events."""
import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys

from coord import expire, hunt, initial, pay, receipt, require
from stage import digest


def read(path):
    return json.loads(path.read_bytes())


def audit(root):
    work, log = root / "work", root / "log"
    cfg = read(root / "task/method.json")
    manifest = root / "manifest.json"
    launch = read(root / "launch.json")
    require(digest(manifest) == launch["manifest"], "stage manifest changed")
    for k, value in read(manifest).items():
        require(digest(root / k) == value, "changed " + k)
    ledger = read(work / "files/.coord/ledger.json")
    require(cfg["benchmark"] == ledger["benchmark"] == read(root / "task/benchmark.json")["benchmark_id"],
            "benchmark mismatch")
    require(cfg["method"] == ledger["method"] == launch["method"] and
            cfg["roles"] == ledger["agents"], "method mismatch")
    committed, selected, pending = {}, {}, {}
    market = initial(cfg) if cfg["method"] == "hunt" else None
    events = ledger["events"]
    for e in events:
        actor = e["actor"]
        require(actor in cfg["roles"], "unregistered actor")
        if market is not None and e["op"] != "commit":
            replay = hunt(market, actor, e["op"], e["args"], e["at"])
            require(replay == e["result"], "invalid market event")
        if e["op"] == "submit":
            require(cfg["roles"][actor] == "worker", "unexpected submitter")
            pending[e["args"][0]] = e["result"]
        if e["op"] != "commit":
            continue
        run, = e["args"]
        items, _ = receipt(work, cfg["benchmark"], run)
        require(set(items) == set(e["result"]) and not (items.keys() & selected.keys()),
                "duplicate or incorrect targets")
        if cfg["method"] == "alpha":
            require(actor == "integrator" and pending.pop(run) == e["result"], "missing review")
        if market is not None:
            expire(market, e["at"])
            for k, item in items.items():
                pay(market, k, actor, run)
                for h, req in market["requests"].items():
                    if h in market["paid"]:
                        continue
                    for solver, text in req["offers"].items():
                        if text in item["aux"].splitlines():
                            pay(market, h, solver, run)
                            break
                market["completed"][k] = run
        selected.update(items)
        committed.update(dict.fromkeys(items, run))
    current = work / "state/refine/selected.json"
    require(ledger["completed"] == committed and
            selected == (read(current) if current.exists() else {}), "ledger differs from Basic")
    if cfg["method"] == "hunt":
        for field in ("prices", "locks", "balance", "paid", "requests", "fees"):
            require(market[field] == ledger[field], "market replay mismatch: " + field)
        paid = ledger["paid"]
        roots = set(cfg["targets"])
        require(paid.keys() & roots == selected.keys(), "wrong root payouts")
        for k in selected:
            require(paid[k]["run"] == committed[k] and paid[k]["amount"] == cfg["prices"][k],
                    "wrong root receipt")
        escrow = sum(ledger["prices"][k] for k in ledger["requests"] if k not in paid)
        require(min(ledger["balance"].values()) >= 0 and
                sum(ledger["balance"].values()) + escrow + ledger["fees"] ==
                cfg["wallet"] * cfg["agents"] + sum(cfg["prices"][k] for k in selected),
                "credits not conserved")
    report = dict(method=cfg["method"], selected=len(selected), targets=len(cfg["targets"]),
                  events=Counter(e["op"] for e in events), smoke=launch["smoke"])
    if launch["smoke"]:
        folder = (work / "state/refine/built").resolve().parent
        require(read(folder / "result.json")["status"] == "passed" and
                read(folder / "manifest.json")["inputs"] == selected, "missing smoke build")
        report.update(validation="passed")
    else:
        result = read(log / "result.json")
        cutoff = log / "cutoff/selected.json"
        require(selected == (read(cutoff) if cutoff.exists() else {}), "cutoff differs from ledger")
        roles = ledger.get("threads", {})
        if roles:
            require(len(set(roles.values())) == len(roles) and
                    all(roles.get(e["actor"]) == e["thread"] for e in events),
                    "invalid thread bindings")
            for e in events:
                if e["op"] == ("submit" if cfg["method"] == "alpha" else "commit"):
                    row = read(work / "state/refine/runs" / e["args"][0] / "result.json")
                    require(row["thread_id"] == e["thread"], "check writer mismatch")
        lines = (json.loads(x) for x in (log / "timeline.jsonl").open())
        tx = [e for e in lines if e["event_type"] == "selection_committed"]
        if roles:
            commits = {e["args"][0]: e["thread"] for e in events if e["op"] == "commit"}
            require(all(commits.get(e["native_run_id"]) == e["thread_id"] for e in tx),
                    "selection writer mismatch")
        require(all(not e["removed"] and not e["replaced"] for e in tx) and
                {k: e["native_run_id"] for e in tx for k in e["added"]} == committed,
                "unaccounted selection")
        require(result["agent_threads"] == cfg["agents"] and result["native_slots"] == 4,
                "configuration mismatch")
        require(not result["environment_changes"], "environment changed")
        if result["validation_status"] == "passed":
            require(selected == read(log / "cutoff/built-selection.json") and
                    set(selected) == set(cfg["targets"]), "unverified targets")
        report.update(validation=result["validation_status"], generation_s=result["generation_seconds"],
                      accounting_complete=result["usage"]["usage_complete"],
                      integrity=result["log_integrity"], independent_audit=result["independent_audit"])
        archive = subprocess.run([sys.executable, "-E", "-B", "-s", "-m", "vero.isabelle.campaign_log",
                                  log.resolve()], cwd=root / "tooling", check=True, capture_output=True)
        require(not any(json.loads(archive.stdout).values()), "Basic archive mismatch")
        report["archive_checksums_ok"] = True
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    print(json.dumps(audit(cli.parse_args().root), indent=2))
