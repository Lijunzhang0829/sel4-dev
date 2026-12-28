"""Create offline samples from archived input at probe enqueue. Only labels use a suffix."""
import argparse
from collections import Counter, defaultdict
from pathlib import Path
import hashlib
import json
import re

DECL = re.compile(r"(?m)^[ \t]*(?:lemma|theorem|corollary|lemmas)\s+([A-Za-z][A-Za-z0-9_']*)(?![\w'])")
CUT = re.compile(r"(?m)^[ \t]*(?:apply|by)\b")
FORBID = re.compile(r"\b(?:sorry|oops|axiomatization|oracle|skip_proof|Skip_Proof|quick_and_dirty|ML|ML_file|method_setup|sledgehammer|smt|setup|tactic|raw_tactic|eval|export_code|external_file)\b")


def check(ok, msg):
    if not ok:
        raise ValueError(msg)


def fp(obj, newline=False):
    txt = json.dumps(obj, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256((txt + ("\n" if newline else "")).encode()).hexdigest()


def request(s, q):
    rid = q["probe_id"]
    check(re.fullmatch("[0-9a-f]{32}", rid) and q["lane"] in {"probe", "probe-long"}, "bad ID")
    raw = (s/"work/state"/q["lane"]/rid/"input").read_bytes()
    ctx = chr(raw[33])
    *parts, body = raw[34:].decode().split(chr(1))
    check(raw[:32].decode() == rid and ctx in "01" and fp([ctx, parts, body]) == q["request_hash"],
          "invalid input hash")
    check([fp(p) for p in parts] == q["prefix_hashes"], "prefix hash mismatch")
    check(not FORBID.search(raw[34:].decode()), "unexpected command in archived proof")
    return ctx, parts, body


def obtains_names(parts):
    # A descriptive syntactic marker, not an Isabelle declaration parser.
    tags = defaultdict(list)
    for part in parts:
        matches = list(DECL.finditer(part))
        for j,m in enumerate(matches):
            end = matches[j+1].start() if j+1 < len(matches) else len(part)
            header = re.split(r"(?m)^\s*(?:by|apply|proof)\b", part[m.end():end])[0]
            tags[m[1]].append(bool(re.search(r"\bobtains\b",header)))
    return sorted(n for n,kinds in tags.items() if kinds == [True])


def make(source, out, lanes):
    out.mkdir(parents=True, exist_ok=False)
    dirs = [out / str(j) for j in range(lanes)]
    for folder in dirs:
        folder.mkdir()
    events = sorted(map(json.loads, (source/"log/timeline.jsonl").read_bytes().splitlines()), key=lambda e:e["utc_ns"])
    final = {e["probe_id"]:e for e in events if e["event_type"] == "probe_finished"}
    # The end status ONLY selects the separate retrospective sample type.
    stats = Counter()
    versions, libraries, catalog = {}, {}, {}
    by_prefix = defaultdict(set)
    prior, reads = defaultdict(set), defaultdict(set)
    rows, answers, dedup = [], {}, {}
    batches, assignments = defaultdict(list), {}
    totals = [0]*lanes
    for e in events:
        kind = e["event_type"]
        if kind == "selection_committed":
            check(not e["replaced"] and not e["removed"],"expected append-only run")
            run = e["native_run_id"]
            check(re.fullmatch("[0-9a-f]{32}", run), "bad native run")
            items = json.loads((source/"work/state/refine/runs"/run/"manifest.json").read_bytes())["inputs"]
            for k in e["added"]:
                item = items[k]
                check(k not in versions and fp(item) == e["versions"][k], "publication drift")
                versions[k] = fp(item, True)
                libraries[k] = set()
                for lib in item.get("libraries", []):
                    p = "Library_" + fp(lib)
                    libraries[k].add(p)
                    catalog[p] = set(DECL.findall(lib["aux"]))
                    by_prefix[fp(lib["aux"]+"\n")].add(p)
        if kind in ("retrieved","library_read"):
            for t in e["target_ids"]:
                pair = e["thread_id"],t
                if kind == "library_read":
                    reads[pair].add(e["provider"])
                    continue
                for h in e["hits"]:
                    if h["state"] == "selected":
                        p = h["id"]
                        check(h["version"] == (p[8:] if p in catalog else versions[p]), "hit changed")
                        prior[pair].add((p,h["name"]))
        if kind != "probe_queued":
            continue
        stop = final[e["probe_id"]]
        real = stop["status"] == "partial"
        if not real and not (stop["status"] == "finished" and e["probe_purpose"] == "proof"):
            continue
        group = "partial" if real else "cut"
        stats[group+"_requests"] += 1
        ctx, parts, body = request(source,e)
        target = e["logical_target"]
        pair = e["thread_id"],target
        active = set(e["closure"])
        active.update(p for t in e["closure"] for p in libraries[t])
        prior_names = {name for p,name in prior[pair] if p in active}
        read_names = {n for p in reads[pair] & active for n in catalog[p]}
        exact = set().union(*(by_prefix[h] for h in e["prefix_hashes"]))
        explicit_names = {n for p in reads[pair] & exact for n in catalog[p]}
        obtains = obtains_names(parts)
        names = sorted(set(DECL.findall("\n".join(parts))))
        if not names:
            stats[group+"_no_declarations"] += 1
        # No name from the target proof body, next step, or final selection is in this list.
        offsets = [len(body)] if real else [m.start() for m in CUT.finditer(body)]
        if not offsets:
            stats[group+"_no_boundary"] += 1
        for pos in offsets:
            text = ctx + chr(1).join(parts + [body[:pos]])
            key = fp([target,text])
            if not real and key in dedup:
                stats["repeated_cut"] += 1
                continue
            if not real:
                dedup[key] = True
            uid = str(len(rows)).zfill(5)
            if target not in assignments:
                assignments[target] = totals.index(min(totals))
            lane = assignments[target]
            totals[lane] += len(text) + 2048
            folder = dirs[lane]
            (folder/(uid+".input")).write_text(text)
            (folder/(uid+".names")).write_text("\n".join(names))
            batches[lane].append(uid)
            rows.append(dict(id=uid, kind=group, target=target, probe=e["probe_id"], pos=pos,
                             state_input=key, lane=lane, prefix_bytes=sum(len(p.encode()) for p in parts),
                             prior_in_closure=sorted(prior_names), read_in_closure=sorted(read_names),
                             read_exact_library_prefix=sorted(explicit_names), obtains=obtains,
                             declared=len(names)))
            if not real:
                # Evaluation labels never enter the container.
                line = body[pos:].splitlines()[0]
                words = set(re.findall(r"[A-Za-z][A-Za-z0-9_']*",line))
                plain = re.fullmatch(r"\s*apply\s*\(\s*(rule|subst)\s+([A-Za-z][A-Za-z0-9_']*)\s*\)\s*", line)
                answers[uid] = dict(next_names=sorted(words.intersection(names)),
                                    plain=(plain[1]+":"+plain[2]) if plain and plain[2] in names else None,
                                    next_command=line.split()[0])
    for lane,folder in enumerate(dirs):
        (folder/"index").write_text("\n".join(batches[lane]))
    (out/"index.json").write_text(json.dumps(dict(stats=stats,rows=rows), indent=2))
    (out/"holdout.json").write_text(json.dumps(answers))
    print(stats, len(rows), [len(batches[i]) for i in range(lanes)], totals)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source",type=Path)
    ap.add_argument("out",type=Path)
    ap.add_argument("--lanes",type=int,default=2)
    args = ap.parse_args()
    make(args.source,args.out,args.lanes)
