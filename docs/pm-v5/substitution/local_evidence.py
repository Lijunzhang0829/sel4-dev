"""Join the archived duplicate search, Isabelle checks and first Probe inputs.

Run with python3 -B docs/pm-v5/substitution/local_evidence.py. No prover runs.
"""
import csv
import hashlib
import json
from collections import defaultdict
from pathlib import Path
import re


HERE = Path(__file__).resolve().parent
AUDIT = HERE.parent / "reuse-20261226"
ROOT = HERE.parents[2] / "reports/proofmason-refine-reuse-a6-auto-8h-20261226-001"
DECL = re.compile(r"(?m)^[ \t]*(?:lemma|theorem|corollary)\s+([\w']+)")


def rows(name):
    with (AUDIT / name).open() as stream:
        return list(csv.DictReader(stream))


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def read_request(event):
    rid = event["probe_id"]
    assert re.fullmatch("[0-9a-f]{32}", rid) and event["lane"] in {"probe", "probe-long"}
    raw = (ROOT / "work/state" / event["lane"] / rid / "input").read_bytes()
    *parts, body = raw[34:].decode().split(chr(1))
    assert raw[:32].decode() == rid and digest([chr(raw[33]), parts, body]) == event["request_hash"]
    assert [digest(part) for part in parts] == event["prefix_hashes"]
    return parts, body


def main():
    history = json.loads((HERE.parent / "reuse-audit/historical_groups.json").read_bytes())
    assert hashlib.sha256((ROOT / "task/benchmark.json").read_bytes()).hexdigest() == history["benchmark_sha256"]
    validation = json.loads((AUDIT / "validation.json").read_bytes())
    selection = (ROOT / "work/state/refine/selected.json").read_bytes()
    assert hashlib.sha256(selection).hexdigest() == validation["selection"]
    selected = json.loads(selection)
    libraries = {"Library_" + digest(lib): lib for c in selected.values() for lib in c.get("libraries", [])}
    attached = {k: {"Library_" + digest(lib) for lib in v.get("libraries", [])} for k, v in selected.items()}
    all_providers = {**selected, **libraries}
    local = {(r["target"], r["name"]) for r in rows("local-decisions.csv")
             if r["choice"] == "local" and r["target_match"] == "aux_lemma"}
    cases = {(r["target"], r["name"], r["source"], r["source_name"]): r for r in rows("local-priority.csv")}
    checks = {r["case"]: r for r in rows("isabelle-runs.csv")}
    assert len(checks) == validation["checks"] == validation["passed"]
    assert all(r["status"] == "passed" and r["request_rc"] == "0" for r in checks.values())
    pairs = {(r["target"], r["name"], r["earlier"], r["earlier_name"]) for r in rows("local-duplicate.csv")
             if r["same_header"] == r["same_proof"] == r["in_scope"] == "True" and r["cycle"] == "False"}
    assert cases.keys() == {p for p in pairs if p[:2] in local}
    wanted = defaultdict(set)
    for target, name, _, _ in pairs:
        wanted[target].add(name)

    published, first, submitted, registered = {}, {}, {}, {}
    with (ROOT / "log/timeline.jsonl").open() as log:
        events = sorted((e for e in map(json.loads, log) if e["event_type"] in
                         {"selection_committed", "probe_queued", "job_submitted", "helper_decision"}),
                        key=lambda e: e["utc_ns"])
    for e in events:
        typ = e["event_type"]
        if typ == "selection_committed":
            assert not e["removed"] and not e["replaced"]
            for target in e["added"]:
                assert target not in published and digest(selected[target]) == e["versions"][target]
                published[target] = e
                for lib in attached[target]:
                    published.setdefault(lib, e)
        elif typ == "job_submitted":
            submitted[e["job_id"]] = e
        elif typ == "helper_decision" and e["choice"] == "local":
            registered.setdefault((e["target_ids"][0], e["name"]), e)
        elif typ == "probe_queued" and e["logical_target"] in wanted:
            target = e["logical_target"]
            if not wanted[target]:
                continue
            parts, body = read_request(e)
            prefix_names = set(DECL.findall("\n".join(parts)))
            body_names = set(DECL.findall(body))
            visible = set(e["closure"]).union(*(attached[k] for k in e["closure"]))
            assert visible <= published.keys()
            for name in wanted[target] & (body_names | prefix_names):
                first[target, name] = e, visible, parts, name in body_names
                wanted[target].remove(name)
    assert published.keys() == all_providers.keys()
    evidence = []
    for key in sorted(pairs):
        target, name, provider, original = key
        probe, visible, parts, in_body = first[target, name]
        source = published[provider]
        accepted_job = submitted[published[target]["job_id"]]
        assert source["utc_ns"] < accepted_job["utc_ns"]
        final = selected[target]["aux"] + "\n" + selected[target]["proof"]
        assert name in DECL.findall(selected[target]["aux"])
        assert original in DECL.findall(all_providers[provider]["aux"])
        uses = re.findall(r"[\w']+", final).count(name) - 1
        original_mentions = re.findall(r"[\w']+", final).count(original)
        case = cases.get(key)
        check = checks.get(target + "-" + name)
        if case:
            assert source["event_id"] == case["published_event"]
            assert registered[target, name]["event_id"] == case["first_local_event"]
            assert check and int(check["uses"]) == uses and original_mentions == 0
            assert int(check["dependencies"]) == int(checks[target + "-control"]["dependencies"])
            if name == "delta_bitmapQ":
                hit, = [part for part in parts if original in DECL.findall(part)]
                assert selected["c0007"]["aux"].strip() in hit and provider == "c0105"
        else:
            assert check is None
        evidence.append(dict(
            target=target, local=name, provider=provider, source=original,
            local_decision=int((target, name) in local), high_probe=int(target in history["groups"]["high_probe"]),
            both=int(target in history["groups"]["both"]), first_probe=probe["probe_id"],
            first_location="body" if in_body else "prefix",
            published_to_first_probe_s=round((probe["utc_ns"] - source["utc_ns"]) / 1e9, 2),
            in_first_probe_closure=int(provider in visible),
            same_name_in_first_prefix=int(any(original in DECL.findall(p) for p in parts)),
            exact_provider_aux_in_first_prefix=int(any(all_providers[provider]["aux"].strip() in p for p in parts)),
            published_to_local_s=case["seconds_to_first_local"] if case else "",
            published_to_submission_s=round((accepted_job["utc_ns"] - source["utc_ns"]) / 1e9, 2),
            final_local_uses=uses, final_source_mentions=original_mentions,
            isolated_check=check["status"] if check else "untested",
            isolated_run=check["run"] if check else ""))
    with (HERE / "local_evidence.csv").open("w") as f:
        writer = csv.DictWriter(f, fieldnames=list(evidence[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(evidence)
    stats = {}
    for group, ids in [("all", set(selected)), *history["groups"].items()]:
        pool = {k for k in local if k[0] in ids}
        subset = {p[:2] for p in pairs if p[0] in ids}
        tested = {p[:2] for p in cases if p[0] in ids}
        stats[group] = dict(targets=len(ids), local_lemmas=len(pool), local_targets=len({t for t, _ in pool}),
                            static_candidates=len(subset), static_targets=len({t for t, _ in subset}),
                            checked_lemmas=len(tested), checked_targets=sorted({t for t, _ in tested}))
    (HERE / "local_summary.json").write_text(json.dumps(stats, indent=2) + "\n")


if __name__ == "__main__":
    main()
