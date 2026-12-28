"""Check same-target file receipts and non-submitting threads for missing draft sites.

Run from repository root: python3 -B docs/pm-v5/substitution/files.py
Reads existing evidence and frozen files. Does not execute the archived proofs.
"""
from collections import Counter, defaultdict
import csv
from hashlib import sha256
import json
import re

from citations import HERE, ROOT, read, read_request, references


def save(name, records):
    with (HERE / name).open("w", newline="") as stream:
        w = csv.DictWriter(stream, records[0].keys(), lineterminator="\n")
        w.writeheader()
        w.writerows(records)


def file_matches(selected, jobs, receipts):
    offers = [e for e in receipts if e["action"] == "offer"]
    reads = [e for e in receipts if e["action"] == "read"]
    sizes = {e["file_bytes"] for e in reads}
    hashes = {e["file_hash"] for e in reads}
    raw = {}
    for role in sorted({e["agent_id"] for e in receipts}):
        assert re.fullmatch("[a-z]+", role)
        root = ROOT / "work" / role
        if root.is_symlink():
            continue
        for path in root.rglob("*"):
            if path.is_symlink() or not path.is_file() or path.stat().st_size not in sizes:
                continue
            data = path.read_bytes()
            h = sha256(data).hexdigest()
            if h in hashes:
                raw[h] = data
    stats = Counter(offers=len(offers), reads=len(reads))
    matches = defaultdict(list)
    for e in reads:
        t, = e["target_ids"]
        h = e["file_hash"]
        job = jobs[t]
        if e["utc_ns"] >= job["utc_ns"] or e["thread_id"] != job["thread_id"]:
            continue
        earlier = [o for o in offers if o["file_hash"] == h and o["target_ids"] == [t]
                   and o["agent_id"] != e["agent_id"] and o["utc_ns"] < e["utc_ns"]]
        if not earlier:
            continue
        stats["same_target_prior_other_role"] += 1
        if h not in raw:
            continue
        assert len(raw[h]) == e["file_bytes"]
        stats["hash_recovered"] += 1
        text = raw[h].decode().strip()
        item = selected[t]
        field = next((k for k in ("aux", "proof") if text and text in item[k]), None)
        if field is None:
            if any(text and text in b["aux"] for b in item.get("libraries", [])):
                field = "library_aux"
            else:
                try:
                    obj = json.loads(raw[h])
                except ValueError:
                    continue
                if obj not in item.get("libraries", []):
                    continue
                field = "lib_descriptor"
        stats["matched_reads"] += 1
        matches[t, h, field].append((e, earlier))
    stats["matched_files"] = len(matches)
    stats["matched_targets"] = len({k[0] for k in matches})
    stats.update(k for _, _, k in matches)
    assert stats["matched_reads"] == 54 and len(matches) == 30
    return stats, matches, raw


def main():
    cohort, selected, _, _, _, jobs, _, events = read()
    evidence = (HERE / "citation-evidence.csv").read_bytes()
    rows = [r for r in csv.DictReader(evidence.decode().splitlines()) if r["initial_scope"] == "no_probe_site"]
    wanted = defaultdict(dict)
    for r in rows:
        key = r["target"], r["provider"], r["name"]
        assert not r["first_probe"] and key[2] not in wanted[key[0]]
        wanted[key[0]][key[2]] = key
    receipts, ends = [], {}
    for e in map(json.loads, (ROOT / "log/timeline.jsonl").open()):
        if e["event_type"] == "proof_file":
            receipts.append(e)
        if e["event_type"] == "probe_finished":
            ends[e["probe_id"]] = e
    stats, files, raw = file_matches(selected, jobs, receipts)
    # Use all final locations. A match requires the citation token itself to
    # be inside the unique copied span AND a proof reference in the source.
    locations = defaultdict(list)
    by_line = defaultdict(set)
    for t, names in wanted.items():
        for field in ("aux", "proof"):
            body = selected[t][field]
            for _, n, pos, _ in references(body, names):
                key = names[n]
                line = body.count("\n", 0, pos) + 1
                text = body.splitlines()[line-1].strip()
                locations[key].append((field, pos, line, text))
                by_line[key].add(text)
    assert all(len(locations[r["target"], r["provider"], r["name"]]) == int(r["sites"]) for r in rows)
    hits, probes = defaultdict(list), defaultdict(list)
    sites = []
    for (t, h, field), chain in sorted(files.items()):
        if field not in ("aux", "proof"):
            continue
        data = raw[h].decode()
        fragment = data.strip()
        begin = len(data) - len(data.lstrip())
        final = selected[t][field]
        assert final.count(fragment) == 1
        offset = final.index(fragment)
        file_refs = {(name, pos) for _, name, pos, _ in references(data, wanted[t])}
        first, offers = min(chain, key=lambda pair: pair[0]["utc_ns"])
        offer = min(offers, key=lambda e: e["utc_ns"])
        job = jobs[t]
        for name, key in wanted[t].items():
            for loc, pos, line, text in locations[key]:
                if loc != field or not (offset <= pos and pos+len(name) <= offset+len(fragment)):
                    continue
                src = pos-offset+begin
                assert (name, src) in file_refs and data[src:src+len(name)] == name
                file_line = data.count("\n", 0, src)+1
                assert data.splitlines()[file_line-1].strip() == text
                record = dict(target=t, provider=key[1], name=name, field=field, final_line=line,
                              final_offset=pos, sha256=h, file_line=file_line, file_offset=src,
                              sender=offer["agent_id"], reader=first["agent_id"],
                              offer=offer["event_id"], read=first["event_id"],
                              read_to_submit_s=round((job["utc_ns"]-first["utc_ns"])/1e9, 2),
                              same_attempt=int(any(e["attempt_id"] == job["attempt_id"] for e,_ in chain)),
                              line=text)
                hits[key].append(record)
                sites.append(record)
    # Probe names are syntactic witnesses, including unsuccessful drafts.
    # Count the first matching call in each request independently of file matches.
    count = Counter()
    offered = {e["event_id"]: e for e in receipts if e["action"] == "offer"}
    linked = {}
    for e in events:
        if e["event_type"] != "probe_queued" or e["probe_purpose"] not in {"helper","proof"}:
            continue
        t = e["logical_target"]
        if t not in wanted or e["utc_ns"] >= jobs[t]["utc_ns"] or e["thread_id"] == jobs[t]["thread_id"]:
            continue
        count["queued"] += 1
        _, body = read_request(e)
        f = ends[e["probe_id"]]
        seen = set()
        for _, n, pos, _ in references(body, wanted[t]):
            key = wanted[t][n]
            line = body.count("\n", 0, pos) + 1
            text = body.splitlines()[line-1].strip()
            exact = text in by_line[key]
            complete = f["status"] == "finished" and f["utc_ns"] < jobs[t]["utc_ns"]
            for site in hits[key]:
                offer = offered[site["offer"]]
                if (complete and text == site["line"] and e["thread_id"] == offer["thread_id"]
                        and f["utc_ns"] < offer["utc_ns"]):
                    linked.setdefault(key, (e["probe_id"], line, site["offer"], site["final_line"]))
            if (key, exact) in seen:
                continue
            seen.add((key, exact))
            probes[key].append((e["probe_id"], line, e["agent_id"], f["status"], exact, complete))
        count["matching_requests"] += bool(seen)
    details = []
    for r in rows:
        k = r["target"], r["provider"], r["name"]
        fs, ps = hits[k], probes[k]
        witness = max(ps, key=lambda p: (p[4] and p[5], p[4], p[5]), default=None)
        pid, src_line, offer_id, dest_line = linked.get(k, ("", "", "", ""))
        details.append(dict(target=k[0], provider=k[1], name=k[2], high=int(r["high"]), core=int(r["core"]),
                            sites=len(locations[k]), file_sites=len({(s["field"],s["final_offset"]) for s in fs}),
                            file=int(bool(fs)), same_attempt_file=int(any(s["same_attempt"] for s in fs)),
                            other_probe=int(bool(ps)), other_finished=int(any(p[5] for p in ps)),
                            same_line=int(any(p[4] for p in ps)), same_line_finished=int(any(p[4] and p[5] for p in ps)),
                            both=int(bool(fs and ps)), union=int(bool(fs or ps)),
                            neither=int(not (fs or ps)), file_or_same_line_finished=int(bool(fs) or any(p[4] and p[5] for p in ps)),
                            sender_finished_before_offer=int(k in linked), sender_probe=pid,
                            sender_line=src_line, sender_offer=offer_id, sender_final_line=dest_line,
                            probe=witness[0] if witness else "", probe_line=witness[1] if witness else "",
                            actor=witness[2] if witness else "", status=witness[3] if witness else ""))
    def summarize(group):
        result = dict(combinations=len(group), targets=len({r["target"] for r in group}))
        for k in ("sites", "file_sites", "file", "same_attempt_file", "other_probe", "other_finished",
                  "same_line", "same_line_finished", "both", "union", "neither", "file_or_same_line_finished",
                  "sender_finished_before_offer"):
            result[k] = sum(r[k] for r in group)
        result["file_only"] = result["file"]-result["both"]
        result["other_probe_only"] = result["other_probe"]-result["both"]
        result["file_targets"] = sorted({r["target"] for r in group if r["file"]})
        result["probe_targets"] = sorted({r["target"] for r in group if r["other_probe"]})
        return result

    groups = {label: summarize([r for r in details if r["target"] in ids]) for label, ids in (
        ("all", set(selected)), ("high", cohort["groups"]["high_probe"]), ("core", cohort["groups"]["both"]))}
    assert [g["combinations"] for g in groups.values()] == [598, 400, 301]
    stats["files_with_missing_sites"] = len({(s["target"], s["sha256"]) for s in sites})
    summary = dict(run=ROOT.name, evidence_sha256=sha256(evidence).hexdigest(), receipts=stats,
                   non_submitter_probe_requests=count, groups=groups,
                   targets={t:summarize([r for r in details if r["target"] == t]) for t in sorted(wanted)
                            if any(k[0] == t and v for k,v in (*hits.items(), *probes.items()))})
    save("files.csv", details)
    save("files-sites.csv", sites)
    (HERE / "files.json").write_text(json.dumps(summary, indent=2)+"\n")
    print(json.dumps(groups, indent=2))


if __name__ == "__main__":
    main()
