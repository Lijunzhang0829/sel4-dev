"""Look for a local helper used in a finished Probe, replaced in the selected aux.

Usage: python3 -B docs/pm-v5/substitution/local_drafts.py
"""
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import csv
import json
import re
import sys

from local_evidence import AUDIT, HERE, ROOT, digest, read_request, rows as audit_rows

sys.path.insert(0, str(HERE.parents[2]))
from regen.v5.work.usage_examples import _references, mask_syntax


HEAD = re.compile(r"(?m)^[ \t]*(?:(?:lemma|theorem|corollary)\s+([\w']+)|"
                  r"(?:lemmas|definition|abbreviation|context|end|declare|interpretation)\b)")
PROOF = re.compile(r"(?<![\w.])(?:proof|apply|by|unfolding|using)\b")
TOKEN = re.compile(r'''"(?:\\.|[^"\\])*"|\\<[^>]*>|[\w']+|[^\s]''', re.S)


@dataclass
class Unit:
    statement: tuple
    code: str
    proof: str
    line: int


def units(body):
    code, display = mask_syntax(body, keep_cartouches=True)
    heads = list(HEAD.finditer(code))
    out = {}
    for i, m in enumerate(heads):
        if not m[1]:
            continue
        end = heads[i+1].start() if i+1 < len(heads) else len(body)
        if start := PROOF.search(code, m.end(), end):
            cut = start.start()
            head = tuple(TOKEN.findall(display[m.end():cut]))
            unit = Unit(head, code[cut:end], display[cut:end], 1 + code.count("\n", 0, cut))
            out[m[1]] = unit if m[1] not in out else None
    return {n: v for n, v in out.items() if v and v.statement}


def calls(unit, wanted):
    for qualifier, name, offset, _ in _references(unit.code, wanted, ()):
        if not qualifier:
            rel = unit.code.count("\n", 0, offset)
            yield name, unit.line + rel, unit.proof.splitlines()[rel].strip()


def main():
    validation = json.loads((AUDIT / "validation.json").read_bytes())
    raw = (ROOT / "work/state/refine/selected.json").read_bytes()
    assert sha256(raw).hexdigest() == validation["selection"]
    recall = {(r["target"], r["provider"], r["name"]): r for r in audit_rows("recall-pairs.csv")}
    selected = json.loads(raw)
    items = dict(selected)
    attached = defaultdict(set)
    for t, entry in selected.items():
        for lib in entry.get("libraries", []):
            p = "Library_" + digest(lib)
            attached[t].add(p)
            items[p] = lib
    decls = {k: units(v["aux"]) for k, v in items.items()}

    @lru_cache(None)
    def scope(k):
        return {k}.union(*(scope(i) for i in set(items[k]["imports"]) | attached[k]))

    @lru_cache(None)
    def names(k):
        return set().union(*(decls[i].keys() for i in scope(k)))

    with (ROOT / "log/timeline.jsonl").open() as f:
        events = sorted((e for e in map(json.loads, f) if e["event_type"] in {
            "selection_committed", "job_submitted", "helper_decision", "probe_queued", "probe_finished",
            "peer_exchange"
        }), key=lambda e: e["utc_ns"])
    finished, jobs, accepted, published = {}, {}, {}, {}
    imports = defaultdict(list)
    messages = defaultdict(list)
    for e in events:
        kind = e["event_type"]
        if kind == "job_submitted":
            jobs[e["job_id"]] = e
        if kind == "selection_committed":
            assert not e["removed"] and not e["replaced"]
            for t in e["added"]:
                assert digest(selected[t]) == e["versions"][t] and t not in published
                published[t] = e
                accepted[t] = jobs[e["job_id"]]
        if kind == "probe_finished":
            finished[e["probe_id"]] = e
        if kind == "helper_decision" and e["choice"] == "import":
            imports[e["target_ids"][0], e["provider"], e["name"]].append(e)
        if kind == "peer_exchange" and e.get("reference_hash"):
            messages[e["reference_hash"]].append(e)
    assert selected.keys() == accepted.keys()
    probes, aligned, candidates, rows = set(), set(), set(), {}
    for e in events:
        if e["event_type"] != "probe_queued" or e["probe_purpose"] not in {"helper", "proof"}:
            continue
        target, pid = e["logical_target"], e["probe_id"]
        stop, job = finished[pid], accepted[target]
        if (stop["status"] != "finished" or stop["utc_ns"] >= job["utc_ns"]
                or e["thread_id"] != job["thread_id"]):
            continue
        probes.add((target, pid))
        draft = units(read_request(e)[1])
        prior = set()
        for caller, old in draft.items():
            new = decls[target].get(caller)
            if new and new.statement == old.statement:
                aligned.add((target, caller))
                for local, before_line, before in calls(old, prior):
                    key = target, local, draft[local].statement
                    candidates.add(key)
                    if local in names(target):
                        continue
                    for provider in selected[target]["imports"]:
                        if published[provider]["utc_ns"] >= job["utc_ns"]:
                            continue
                        for source, after_line, after in calls(new, decls[provider]):
                            if source in decls[target] or draft[local].statement != decls[provider][source].statement:
                                continue
                            pattern = r"(?<![\w'.])" + re.escape(local) + r"(?![\w'])"
                            if re.sub(pattern, source, before) != after:
                                continue
                            for d in imports[target, provider, source]:
                                if (d["thread_id"] != e["thread_id"] or d["attempt_id"] != job["attempt_id"]
                                        or not stop["utc_ns"] < d["utc_ns"] < job["utc_ns"]):
                                    continue
                                version = json.dumps(selected[provider], sort_keys=True, ensure_ascii=False) + "\n"
                                assert d["version"] == sha256(version.encode()).hexdigest()
                                when = published[provider]["utc_ns"]
                                assert when < d["utc_ns"]
                                assert provider in published[target]["direct_dependencies"][target]
                                assert {k for k in scope(target) if source in decls[k]} == {provider}
                                evidence = recall[target, provider, source]
                                received = ""
                                if ref := d.get("reference_hash"):
                                    messages_for_ref = messages[ref]
                                    sent, = [m for m in messages_for_ref if m["action"] == "send"
                                             and m["target_ids"] == [provider] and m["peer"] == d["agent_id"]]
                                    recv, = [m for m in messages_for_ref if m["action"] == "receive"
                                             and m["target_ids"] == [target] and m["thread_id"] == d["thread_id"]
                                             and m["peer"] == sent["agent_id"]]
                                    assert sent["utc_ns"] < recv["utc_ns"] < d["utc_ns"]
                                    received = round((e["utc_ns"] - recv["utc_ns"])/1e9, 2)
                                rows.setdefault((key, caller, after_line), dict(
                                    target=target, caller=caller, local=local, provider=provider, source=source,
                                    probe=pid, probe_line=before_line, aux_line=after_line,
                                    uses=len(re.findall(pattern, before)), before=before, after=after,
                                    same_caller_proof=int(re.sub(pattern, source, old.proof).strip() == new.proof.strip()),
                                    same_helper_proof=int(draft[local].proof.strip() == decls[provider][source].proof.strip()),
                                    published_to_probe_s=round((e["utc_ns"]-when)/1e9, 2),
                                    published_to_submission_s=round((job["utc_ns"]-when)/1e9, 2),
                                    receipt_to_probe_s=received,
                                    find_calls=evidence["calls"], find_hit=evidence["actual"],
                                    declared_channels="+".join(d["knowledge_sources"]),
                                    decision=d["event_id"], accepted=published[target]["event_id"]))
            prior.add(caller)
    with (HERE / "local_drafts.csv").open("w") as f:
        writer = csv.DictWriter(f, fieldnames=list(next(iter(rows.values()))), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows.values())
    groups = json.loads((HERE.parent / "reuse-audit/historical_groups.json").read_bytes())["groups"]
    summary = {}
    for group, ids in [("all", set(selected)), ("high_probe", groups["high_probe"]), ("both", groups["both"])]:
        pool = {p for p in candidates if p[0] in ids}
        matches = {key for key, _, _ in rows if key[0] in ids}
        summary[group] = dict(
            targets=len(ids), successful_probes=sum(t in ids for t, _ in probes),
            aligned_callers=sum(t in ids for t, _ in aligned), draft_helpers=len(pool),
            draft_targets=len({k[0] for k in pool}), switched_helpers=len(matches),
            switched_targets=sorted({k[0] for k in matches}),
            switched_uses=sum(r["uses"] for r in rows.values() if r["target"] in ids))
    (HERE / "local_drafts.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
