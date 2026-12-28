"""Optimistic ceiling on reordering *existing* short-run lookups.

Run at the worktree root with a frozen campaign directory. No network, model
or prover. Raw tool arguments never leave memory. Per query we use its original
snapshot, generated slots, tie scores, immutable names, and actual other channels.
We maximize distinct (consumer, provider, helper) labels using bipartite matching.
This hindsight bound relaxes the global top-eight preference and may allow a
different ordering for identical requests. It does not predict proof success.
"""
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

sys.path.insert(0, ".")
from regen.v5.work import native, pmtrace
sys.path.insert(0, "docs/pm-v5/prediction")
import legacy_demand as knowledge_demand
import legacy_graph as knowledge_graph

fp = pmtrace.fingerprint


def read(path):
    return json.loads(path.read_bytes())


def recover(root, requests):
    """Use literal or simple loop words only if their SHA-256 equals the query."""
    wanted = {e["query_hash"] for e in requests}
    home = Path((root/"home-location").read_text().strip())/".codex/sessions"
    out = {}

    def test(x):
        h = hashlib.sha256(x.encode()).hexdigest()
        if h in wanted:
            out[h] = x

    test("")
    for thread in {e["thread_id"] for e in requests}:
        assert re.fullmatch("[0-9a-f-]+", thread)
        for path in home.glob(f"*/*/*/*-{thread}.jsonl"):
            with path.open("rb") as file:
                meta = json.loads(next(file))
                assert meta["type"] == "session_meta" and meta["payload"]["id"] == thread
                for line in file:
                    if b'"custom_tool_call"' not in line:
                        continue
                    o = json.loads(line)
                    p = o["payload"]
                    if (o["type"] != "response_item" or
                            p["type"] != "custom_tool_call" or p["name"] != "exec"):
                        continue
                    for raw in p["input"].splitlines():
                        for text in (raw, raw.replace('\\"','"').replace("\\'","'")):
                            for word in re.findall(r"[\w.']+", text):
                                test(word.strip("'"))
                                test(word)
                            for pattern in (r'"([^"\n]{1,160})"',r"'([^'\n]{1,160})'"):
                                for literal in re.finditer("(?="+pattern+")", text):
                                    test(literal[1])
                            for values, suffix in re.findall(
                                    r"for \w+ in ([\w ]+);.+?\$\{\w+\}(_\w+)", text):
                                for word in values.split():
                                    test(word+suffix)
    return out


def body(root, p):
    raw = (root/"work"/p["diagnostic"]).with_name("input").read_bytes()
    *parts, text = raw[34:].decode().split("\x01")
    assert raw[:32].decode() == p["probe_id"]
    assert fp([chr(raw[33]), parts, text]) == p["request_hash"]
    return text


def demand(root, r):
    pid = r["source_probe_id"]
    row = read(root/"work/state/refine/demands"/(pid+".json"))
    assert row["demand_id"] == r["demand_id"] and row["actor"] == r["thread_id"]
    diag = Path("state")/row["lane"]/pid/"diagnostic.log"
    p = dict(row, diagnostic=str(diag))
    signal = knowledge_demand.analyze(row, row["status"], body(root,p),
                                      (root/"work"/diag).read_text())
    signal["scope_versions"] = row["scope_versions"] or {}
    assert fp(signal) == row["signal_hash"] == r["query_hash"]
    return signal


# Frozen Board.find lexical features. Keep library text in full, mirroring
# 'imports in metadata' in the catalog. Scoring excludes planned and draft
# positions from our pool because those positions are frozen in the page.
def terms(text):
    return {t.lower() for t in re.findall("[a-zA-Z][a-zA-Z0-9']+", text)} - {
        "lemma", "theorem", "corres", "longrightarrow", "and", "top", "lambda", "def"}


def declarations(items):
    docs = defaultdict(list)
    for provider, item in items.items():
        matches = list(re.finditer(r"(?m)^\s*(?:lemma|theorem|corollary)\s+([\w']+)", item["aux"]))
        for i, match in enumerate(matches):
            stop = matches[i+1].start() if i+1<len(matches) else len(item["aux"])
            text = item["aux"][match.start():stop].strip()
            if not provider.startswith("Library_"):
                text = re.split(r"(?m)^\s*(?:by|apply|proof)\b", text)[0]
            docs[provider,match[1]].append((terms(match[1]), terms(text)))
    return docs


def eligible(t, docs, graph, published, spec, query, signal):
    """Return all eligible slots' candidates, including those below the fold."""
    explicit = terms(query)
    wanted = explicit | terms(spec[t]["statement"])
    missing = ""
    if signal:
        missing = signal["missing"].split(".")[-1]
        focused = terms(signal["goal"] + " " + signal["local"]) | explicit
        wanted.update(focused)
        clues = explicit if missing else focused
    scores = {}
    for (p,n), rows in docs.items():
        if p not in published or p == t or (p,n) not in graph.docs or t in graph.closure[p]:
            continue
        scores_here = []
        for title, words in rows:
            if signal and n != missing and not clues.intersection(title | words):
                continue
            if n == missing or wanted.intersection(title | words):
                scores_here.append(len(explicit & words)+3*len(explicit & title))
        if len(scores_here)==1:
            scores[p,n] = scores_here[0]
    return scores


def maximum(slots):
    """Match each distinct gold helper to one historical display position."""
    assigned = {}
    def augment(i, seen):
        for key in sorted(slots[i]):
            if key in seen:
                continue
            seen.add(key)
            if key not in assigned or augment(assigned[key], seen):
                assigned[key] = i
                return True
        return False
    for i in range(len(slots)):
        augment(i, set())
    return len(assigned)


def metrics(rows, targets, first=False):
    original, actual, available, slots = set(), set(), set(), []
    for row in rows:
        if row["t"] not in targets:
            continue
        gold = row["first" if first else "gold"]
        available.update(gold)
        original.update(gold & row["original"])
        actual.update(gold & row["actual"])
        slots.extend(gold & keys for keys in row["slots"] if gold & keys)
    possible = set().union(*slots)
    ceiling = maximum(slots)
    assert len(original) <= ceiling and len(actual) <= ceiling
    def ids(keys):
        return sorted({t for t,p,n in keys})
    return dict(available=len(available), original=len(original), actual=len(actual),
                oracle=ceiling, original_targets=len(ids(original)), actual_targets=len(ids(actual)),
                oracle_targets=len(ids(possible)), oracle_increment=ceiling-len(original),
                room_above_actual=ceiling-len(actual), actual_gains=sorted(actual-original),
                actual_losses=sorted(original-actual), possible_additions=sorted(possible-original),
                targets_missed_by_original=sorted(set(ids(possible))-set(ids(original))),
                targets_missed_by_actual=sorted(set(ids(possible))-set(ids(actual))))


def run(root):
    log = root/"log"
    archive = read(log/"archive.json")
    for k in ("timeline.jsonl", "cutoff/selected.json"):
        assert native.digest((log/k).read_bytes()) == archive[k]
    spec = {c["id"]: c for c in read(root/"task/benchmark.json")["contracts"]}
    selected = read(log/"cutoff/selected.json")
    items = dict(selected)
    for item in selected.values():
        items.update(native.libraries(item))
    docs = declarations(items)
    with TemporaryDirectory() as tmp:
        graph = knowledge_graph.Graph(SimpleNamespace(home=Path(tmp),by_id=spec), selected)
    events = list(map(json.loads,(log/"timeline.jsonl").read_bytes().splitlines()))
    ranks = {r["event_id"]:r for r in events if r["event_type"]=="knowledge_ranked"}
    jobs, final, versions = {}, {}, {}
    snapshots = {fp({}): set()}
    for i,e in enumerate(events):
        if e["event_type"]=="job_submitted":
            jobs[e["job_id"]] = (e["thread_id"],i)
        if e["event_type"]!="selection_committed":
            continue
        assert not (e["removed"] or e["replaced"])
        for t in e["added"]:
            assert fp(selected[t]) == e["versions"][t]
            if e.get("job_id"):
                final[t] = jobs[e["job_id"]]
            for p in [t,*native.libraries(selected[t])]:
                versions[p] = graph.versions[p]
        snapshots[fp(versions)] = set(versions)
    assert versions == graph.versions
    keyword = [r for r in ranks.values() if not r.get("demand_id") and r.get("scores")]
    queries = recover(root,keyword)
    prior_find, prior_body = defaultdict(set), defaultdict(set)
    rows = []
    counts = Counter()
    for i,e in enumerate(events):
        who = e["thread_id"]
        t = e.get("logical_target") or next(iter(e.get("target_ids") or []),None)
        if t not in final or who != final[t][0] or i >= final[t][1]:
            continue
        if e["event_type"]=="probe_finished" and e.get("request_hash") and e["status"]!="service_lost":
            prior_body[t].update(re.findall(r"[\w']+",body(root,e)))
        if e["event_type"]!="retrieved":
            continue
        seen = prior_find[t].copy()
        for h in e["hits"]:
            if h["state"]=="selected" and graph.versions.get(h["id"])==h["version"]:
                prior_find[t].add((h["id"],h["name"]))
        if not e.get("ranking_id"):
            continue
        r = ranks[e["ranking_id"]]
        source = "probe" if r.get("demand_id") else "keyword"
        assert r["thread_id"]==who and r["target_ids"]==[t] and r["policy"]=="on"
        counts["matched_requests"] += 1
        if r["status"]=="not_actionable":
            assert not e["hits"]
            counts["ineligible_diagnostics"] += 1
            continue
        assert r["status"]=="ranked" and r["returned"]==len(e["hits"])
        published = snapshots[r["graph"]["snapshot_hash"]]
        assert sum(len(graph.sources[p]) for p in published) == r["graph"]["helpers"]
        assert sum(len(graph.cited.get(p,())) for p in published) == r["graph"]["citations"]
        gold = {(t,p,n) for p,n in graph.cited[t] if p in published}
        scores = r["scores"]
        query = ""
        signal = None
        if scores:
            if source=="probe":
                signal = demand(root,r)
                query = signal["missing"]
            else:
                query = queries[r["query_hash"]]
            pool = eligible(t,docs,graph,published,spec,query,signal)
            assert len(pool)==r["candidates"], (t,len(pool),r["candidates"])
            counts["checked_pools_"+source] += 1
            counts["max_scored_slots"] = max(counts["max_scored_slots"],len(scores))
        exact = query.strip().split(".")[-1]
        # Intersect with first exposures only after reconstructing the page.
        # This keeps the observed text and prior retrieval trace fixed.
        first = {(t,p,n) for _,p,n in gold if (p,n) not in seen
                 and n not in prior_body[t] and n not in query}
        original, actual, slots = set(), set(), []
        positions = {s["output_slot"]:s for s in scores}
        for pos,h in enumerate(e["hits"],1):
            if h.get("origin")!="generated" or h["state"]!="selected":
                continue
            key = t,h["id"],h["name"]
            assert h["id"] in published and h["version"]==graph.versions[h["id"]]
            actual.add(key)
            if pos not in positions:
                original.add(key)
                slots.append({key})
                continue
            score = positions[pos]
            assert score["returned_hit_id"] == h["hit_id"]
            prior = score.get("baseline",h)
            old = t,prior["id"],prior["name"]
            original.add(old)
            assert pool[old[1:]] == pool[key[1:]] == score["query_score"]
            if old[2] == exact:
                assert key==old
                slots.append({key})
            else:
                slots.append({k for k in gold if k[2]!=exact
                              and pool.get(k[1:])==score["query_score"]})
        counts["max_gold_per_request"] = max(counts["max_gold_per_request"],
                                              maximum([k & gold for k in slots]))
        rows.append(dict(t=t,source=source,original=original,actual=actual,
                         gold=gold,first=first,slots=slots))
    groups = {"all":set(final)}
    frozen = read(Path("docs/pm-v5/reuse-audit/historical_groups.json"))
    if native.digest((root/"task/benchmark.json").read_bytes()) == frozen["benchmark_sha256"]:
        groups.update({k:set(frozen["groups"][k]) & final.keys()
                       for k in ("high_probe","deadline_tail","both")})
    out = dict(run=root.name,selected=len(selected),event_counts=counts,
               excluded_no_job=sorted(selected.keys()-final.keys()),
               labels=sum(map(len,graph.cited.values())),results={})
    for name, targets in groups.items():
        result = out["results"][name] = dict(targets=len(targets))
        for source in ("all","keyword","probe"):
            subset = [r for r in rows if source=="all" or r["source"]==source]
            result[source] = dict(lookups=sum(r["t"] in targets for r in subset),
                                  all=metrics(subset,targets), first=metrics(subset,targets,True))
    return out


if __name__=="__main__":
    print(json.dumps(run(Path(sys.argv[1])),indent=2,ensure_ascii=False))
