"""Paired end-to-end CLI samples on historical snapshots. Never submit a proof."""
import argparse
import json
import os
from pathlib import Path
import shutil
from statistics import median
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
from replay import archive, HERE
from regen.v5.__main__ import prepare
from regen.v5.work import prepare_facts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed",type=Path)
    args = parser.parse_args()
    seed = args.seed.resolve()
    expected = json.loads((HERE.parent/"query-lifecycle/merge-risk.json").read_bytes())["environment"]
    if not prepare_facts.verified(seed,expected):
        raise ValueError("Unverified foundation seed")
    # Uniform by query ordinal, never selected by observed relevance or outcomes.
    requests = {archive.queries[round((len(archive.queries)-1)*j/11)]["i"] for j in range(12)}
    records = []
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)/"stage"
        prepare(archive.D/"task/benchmark.json",stage)
        work = stage/"work"
        (work/"synthetic").mkdir()
        shutil.copyfile(stage/"task/benchmark.json",work/"synthetic/contracts.json")
        shutil.copytree(seed, work/"state/foundation")
        cmd = ["./pm","--synthetic"]
        env = dict(os.environ,PYTHONDONTWRITEBYTECODE="1")
        subprocess.check_output(cmd+["status"],cwd=work,env=env)
        home = work/"state/synthetic"
        timeline = work/"state/timeline.jsonl"
        selected, drafts = {}, {}
        with (archive.D/"log/timeline.jsonl").open("rb") as stream, timeline.open("wb") as ledger:
            for i,line in enumerate(stream):
                event=json.loads(line)
                if i in requests:
                    ledger.flush()
                    size=ledger.tell()
                    (home/"selected.json").write_text(json.dumps(selected))
                    (home/"board.json").write_text(json.dumps(dict(owners={},needs={},drafts=drafts,events=[])))
                    t,=event["target_ids"]
                    query=archive.query_text[event["query_hash"]]
                    row=dict(ordinal=i,event_id=event["event_id"],target=t,accepted=len(selected),bytes_prior=size)
                    for policy in (("K0","K4") if len(records)%2==0 else ("K4","K0")):
                        start=time.perf_counter()
                        raw=subprocess.check_output(cmd+["find","--target",t,"--",query],cwd=work,
                                                    env=dict(env,PM_RETIREMENT=policy))
                        elapsed=time.perf_counter()-start
                        with timeline.open("rb") as src:
                            src.seek(size)
                            logged=json.loads(src.read())
                        ledger.truncate(size)
                        assert logged["event_type"]=="retrieved"
                        if policy=="K4":
                            assert not logged["retirement"]["fallback"], logged["retirement"]
                            assert logged["retirement"]["journal_bytes"] == size
                        hits=json.loads(raw)
                        row[policy]=dict(wall_ms=round(elapsed*1000,2),bytes=len(raw),
                                         returned=len(hits),digest=logged["query_hash"])
                    assert row["K0"].pop("digest")==row["K4"].pop("digest")==event["query_hash"]
                    records.append(row)
                    if len(records)==len(requests):
                        break
                kind=event["event_type"]
                if kind=="selection_committed":
                    assert not event["removed"] and not event["replaced"]
                    for p in event["added"]:
                        selected[p]=archive.sel[p]
                    assert archive.digest(selected)==event["after"]
                    # The synthetic Inventory namespace isolates this test.
                    event["scope"]="synthetic"
                    line=(json.dumps(event,separators=(",",":"))+"\n").encode()
                if kind=="board_share":
                    t,=event["target_ids"]
                    version=event["version"]
                    drafts[t]=dict(version=version,text=archive.load("work/state/refine/drafts/"+version+".json"))
                ledger.write(line)
    assert len(records)==12
    report=dict(run=archive.D.name,
                notes="12 evenly spaced requests, alternating K0/K4 order. Fresh pm process, real base index, "
                      "frozen selections and drafts, no task-owner metadata. Wall time includes process startup.",
                samples=records)
    for policy in ("K0","K4"):
        report[policy]=dict(median_ms=median(r[policy]["wall_ms"] for r in records),
                            bytes=sum(r[policy]["bytes"] for r in records))
    print(json.dumps(report,indent=2))


if __name__=="__main__":
    main()
