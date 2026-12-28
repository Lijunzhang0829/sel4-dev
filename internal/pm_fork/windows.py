"""Offline historical cuts. Check for premature or duplicated joint-proof credit."""
import argparse
from collections import Counter
import json
from pathlib import Path

from regen.v5.analysis.archive import load, unique
from regen.v5.analysis.model import Report
from . import history
from .store import require, digest, encode


def cut(data, source, at):
    # Use original run manifests and a checked selection hash chain for this time.
    selected = history.project(source, at, include_selection=True)["selected"]
    events = data["events"]
    clock = data["clock"]
    left = [e for e in events if clock(e) is not None and clock(e) <= at]
    seen = {e["event_id"] for e in left}
    # Never allow a later board transfer to assign an earlier request.
    owners = dict(data["owners"])
    later = [e for e in events if e["event_id"] not in seen]
    for e in sorted(later, key=lambda r:r.get("seq", 0) or 0, reverse=True):
        if e["event_type"] in ("board_retire", "board_assign"):
            for t in e["target_ids"]:
                owners[t] = e.get("previous") if e["event_type"] == "board_assign" else e["worker"]
    report = Report(**dict(data, selected=selected, events=left, owners=owners)).run()
    # Only returns aggregates. The source's terminal token counts do not describe the prefix.
    return report, seen


def compare(source, cuts, groups=None):
    data = load(source, groups)
    full = Report(**data).run()
    rows = []
    for at in cuts:
        earlier, seen = cut(data, source, at)
        cross = Counter()
        for r in full["dependencies"]:
            if r["event"] in seen and r.get("fulfilled") and r["fulfilled"] not in seen and r["cross_role"]:
                cross["provider_accepted_later"] += 1
        for r in full["flow"]:
            if r["publication"] in seen and r["accepted"] not in seen:
                cross["earlier_provider_later_import"] += 1
        for r in full["edges"]:
            if r["relation"] == "received" and r["send"] in seen and r["event_id"] not in seen:
                cross["message"] += 1
        for r in full["artifacts"]:
            if r["joint"] and set(r["offers"]) & seen and not set(r["receipts"]) & seen:
                cross["earlier_delivery_later_integration"] += 1
        elapsed = earlier["summary"]
        rows.append(dict(seconds=at, accepted=elapsed["groups"]["all"]["accepted"],
                         assists=Counter(r["relation"] for r in earlier["edges"]
                                         if r["source"].startswith("agent:") and
                                         r["destination"].startswith("obligation:")),
                         retained_files=elapsed["counts"]["retained_files"], links_across_cut=cross))
    # Simulate a reader replaying an overlapping suffix at a restart boundary.
    original = data["events"]
    overlap = len(original)//2
    replay = unique(original[:overlap]+original[max(0, overlap-100):], data["provenance"]["run"])
    replayed = Report(**dict(data, events=replay)).run()
    require(digest(encode(full)) == digest(encode(replayed)), "Duplicate evidence after overlapping replay")
    return dict(cuts=rows, replay_equal=True, final_accepted=len(data["selected"]),
                retained_files=full["summary"]["counts"]["retained_files"])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("cuts", nargs="+", type=int)
    cli.add_argument("--groups", type=Path)
    print(json.dumps(compare(**vars(cli.parse_args())), indent=2))
