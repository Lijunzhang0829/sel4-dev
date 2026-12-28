"""Offline next-Probe retrieval of previously unnamed Arch bindings on reuse-001."""
import csv
import heapq
import json
import math
import re
import sys
from collections import Counter, defaultdict
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from statistics import mean

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "query-lifecycle"))
from replay_queries import ROOT, STAGE, archive_key, foundation, prepare_facts, request
from regen.v5.work import usage_examples as syntax
from diagnostic import extract
from substitution.history import AMBIGUOUS, BIND, fp

BUDGETS = (2, 4, 6, 8, 12)
VARIANTS = ("target", "command", "diagnosis")
WORD = re.compile(r"(?<![\w'.?])[A-Za-z][\w']*(?:\.[A-Za-z][\w']*)*")
SUFFIX = re.compile(r"(_def|\.simps|\.defs|\.cases|\.intros)$")


def terms(text):
    return {word.rsplit(".", 1)[-1] for word in WORD.findall(re.sub(r"\\<[^>]+>", " ", text))
            if len(word.rsplit(".", 1)[-1]) >= 3}


class Facts:
    def __init__(self, db):
        self.aliases = dict(db.execute("SELECT name,entry FROM aliases WHERE kind='fact'"))
        self.tails = {name.rsplit(".", 1)[-1] for name in self.aliases}
        self.names = {}
        self.postings = defaultdict(dict)
        for i, name, body in db.execute("SELECT id,canonical,body FROM entries WHERE kind='fact'"):
            self.names[i] = name
            for word in terms(body):
                self.postings[word][i] = 1
            for word in terms(SUFFIX.sub("", name)):
                self.postings[word][i] = 4

    def mentions(self, text):
        return {self.aliases[w] for w in WORD.findall(text) if w in self.aliases}

    def references(self, body):
        code = syntax.mask_syntax(body)[0]
        refs = syntax._references(code, self.tails, BIND.findall(code))
        return {self.aliases[w] for q, n, _, _ in refs
                if (w := f"{q}.{n}" if q else n) in self.aliases and w not in AMBIGUOUS}

    @lru_cache(maxsize=64)
    def scores(self, words):
        scores = Counter()
        for word in sorted(words):
            matches = self.postings.get(word)
            if matches and len(matches) <= len(self.names) / 10:
                idf = math.log(len(self.names) / len(matches))
                for i, weight in matches.items():
                    scores[i] += weight * idf
        return scores

    def predict(self, statement, seen, diag):
        target = terms(statement)
        command = target | terms(diag["command"])
        diagnosis = command | terms(diag["goal"]) | terms(diag["error"])
        orders = {}
        for variant, words in zip(VARIANTS, (target, command, diagnosis)):
            scores = self.scores(frozenset(words))
            order = heapq.nsmallest(max(BUDGETS), scores.keys() - seen,
                                    key=lambda i: (-scores[i], self.names[i]))
            orders[variant] = "|".join(self.names[i] for i in order)
        return orders


def streams():
    queues, finished = {}, {}
    with (STAGE / "log/timeline.jsonl").open() as events:
        for e in map(json.loads, events):
            if e["event_type"] in ("probe_queued", "probe_finished"):
                store = queues if e["event_type"] == "probe_queued" else finished
                assert e["probe_id"] not in store
                store[e["probe_id"]] = e
    assert queues.keys() == finished.keys()
    groups = defaultdict(list)
    for pid, q in queues.items():
        e = finished[pid]
        assert all(q[k] == e[k] for k in ("thread_id", "logical_target", "probe_purpose"))
        assert q["thread_id"] and q["monotonic_ns"] < e["monotonic_ns"]
        groups[q["thread_id"], q["logical_target"]].append((q["monotonic_ns"], e))
    for events in groups.values():
        yield sorted(events, key=lambda x: x[0])


def read_input(e):
    raw = (STAGE / "work" / e["diagnostic"]).with_name("input").read_bytes()
    assert raw[:32].decode() == e["probe_id"] and raw[34:].count(b"\1") == e["prefix_segments"]
    text = raw[34:].decode()
    *parts, body = text.split("\1")
    assert fp([chr(raw[33]), parts, body]) == e["request_hash"]
    return text


def next_labels(facts, nxt):
    if nxt["probe_purpose"] == "query":
        category, names, _ = request(STAGE, nxt)
        if category == "thm":
            return "thm", {facts.aliases[n] for _, n in names if n in facts.aliases}
    if nxt["probe_purpose"] in ("proof", "helper"):
        return "reference", facts.references(read_input(nxt).split("\1")[-1])
    return "other", set()


def replay(facts, statements, hard):
    rows, counts = [], {"all": Counter(), "high_probe": Counter()}
    for stream in streams():
        t = stream[0][1]["logical_target"]
        seen = facts.mentions(statements[t])
        last_end = 0
        for pos, (_, e) in enumerate(stream):
            raw = read_input(e)
            seen.update(facts.mentions(raw))
            seen.update(facts.mentions((STAGE / "work" / e["diagnostic"]).read_text()))
            last_end = max(last_end, e["monotonic_ns"])
            if e["status"] not in ("partial", "error") or e["probe_purpose"] not in ("proof", "helper"):
                continue
            if pos + 1 == len(stream):
                reason = "no_next"
            elif last_end > e["monotonic_ns"] or last_end >= stream[pos + 1][0]:
                reason = "overlap"
            else:
                # Rank before reading the next request. All earlier queued
                # probes in this stream have finished by this point.
                diag = extract(e, raw.split("\1")[-1])
                orders = facts.predict(statements[t], seen, diag)
                start, nxt = stream[pos + 1]
                label, ids = next_labels(facts, nxt)
                fresh = ids - seen
                reason = label if fresh or label == "other" else label + "_no_new"
            counts["all"][reason] += 1
            if t in hard:
                counts["high_probe"][reason] += 1
            if reason not in ("thm", "reference"):
                continue
            row = dict(target_id=t, high_probe=int(t in hard), probe=e["probe_id"],
                       status=e["status"], next_probe=nxt["probe_id"], next_purpose=nxt["probe_purpose"],
                       gap_ns=start-e["monotonic_ns"], label=label, goal=int(bool(diag["goal"])),
                       fresh="|".join(sorted(facts.names[i] for i in fresh)), **orders)
            rows.append(row)
    return counts, rows


def summarize(rows):
    labels = [set(r["fresh"].split("|")) for r in rows]
    n = sum(map(len, labels))
    result = dict(pairs=len(rows), targets=len({r["target_id"] for r in rows}),
                  with_goal=sum(r["goal"] for r in rows), new_bindings=n)
    for k in BUDGETS:
        metrics = result[f"at_{k}"] = {}
        hits = {}
        for variant in VARIANTS:
            found = [len(y.intersection(r[variant].split("|")[:k])) for y, r in zip(labels, rows)]
            hits[variant] = {i for i, count in enumerate(found) if count}
            by_target = defaultdict(list)
            for r, count in zip(rows, found):
                by_target[r["target_id"]].append(bool(count))
            metrics[variant] = dict(hit_pairs=len(hits[variant]), found=sum(found),
                                    recall=round(sum(found) / n, 5),
                                    macro_hit=round(mean(map(mean, by_target.values())), 5))
        for baseline in ("target", "command"):
            metrics[f"diagnosis_vs_{baseline}"] = dict(
                gained=len(hits["diagnosis"] - hits[baseline]),
                lost=len(hits[baseline] - hits["diagnosis"]))
    return result


def main():
    benchmark = STAGE / "task/benchmark.json"
    groups = json.loads((HERE.parent / "reuse-audit/historical_groups.json").read_bytes())
    assert prepare_facts.sha(benchmark) == groups["benchmark_sha256"]
    timeline = prepare_facts.sha(STAGE / "log/timeline.jsonl")
    assert timeline == json.loads((HERE.parent / "substitution/assumptions.json").read_bytes())["timeline_sha256"]
    statements = {c["id"]: c["statement"] for c in json.loads(benchmark.read_bytes())["contracts"]}
    env = archive_key(STAGE)
    folder = ROOT / "reports/pm-foundation" / env
    meta = prepare_facts.verified(folder, env)
    if meta is None:
        raise ValueError(f"Missing or incompatible index in {folder}")
    with closing(foundation.connect(folder / "base.sqlite", env)) as db:
        facts = Facts(db)
    counts, rows = replay(facts, statements, set(groups["groups"]["high_probe"]))
    result = dict(stage=STAGE.name, timeline_sha256=timeline,
                  benchmark_sha256=groups["benchmark_sha256"], index=meta, facts=len(facts.names),
                  coverage=counts)
    for label in ("thm", "reference"):
        subset = [r for r in rows if r["label"] == label]
        result[label] = dict(all=summarize(subset),
                             high_probe=summarize([r for r in subset if r["high_probe"]]))
    with (HERE / "base_pairs.csv").open("w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    (HERE / "base_summary.json").write_text(json.dumps(result, indent=2) + "\n")
    print(counts)


if __name__ == "__main__":
    main()
