"""Audit how a named helper entered view. No model, checker, or raw transcript export."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from regen.v5.analysis.archive import load, sha
from regen.v5.analysis.model import Report
from regen.v5.knowledge import _digest
from regen.v5.work.native import Inventory

WORD = re.compile(r"[\w']+")
DECL = re.compile(r"(?m)^[ \t]*(?:lemma|theorem|corollary|lemmas)\s+([\w']+)")
CATALOG = re.compile(r"(?m)^\s*(?:lemma|theorem|corollary|lemmas)\s+([\w']+)")
SHOW = re.compile(r"(?<![\w-])pm\s+show\s+['\"]?(c\d{4,})(?!\w)")
HEADER = re.compile(r"(?m)^theory Goal_(c\d{4,})\s*$")
STATUS = re.compile(r"(?m)^\s*(?:\d+[:\-])?[ \t]*(?:lemma|theorem|corollary|lemmas)\s+([\w']+)")


def matched_prefix(content, expected):
    """Names inside an unbroken exact prefix, from 'theory Goal_ID' through the declaration."""
    result = defaultdict(set)
    for m in HEADER.finditer(content):
        p = m[1]
        if p not in expected:
            continue
        for actual, archived in zip(content[m.start():].splitlines(), expected[p].splitlines()):
            if actual != archived:
                break
            decl = DECL.match(actual)
            if decl:
                result[p].add(decl[1])
    return result


def matching_copies(work, names, expected):
    """Identify grep-labelled declaration lines in complete byte-verified local copies."""
    result = set()
    for line in names:
        match = re.fullmatch(r"([\w./-]+):(?:\d+:)?([ \t]*(?:lemma|theorem|corollary|lemmas)\s+([\w']+).*)", line)
        if not match:
            continue
        file, text, name = match.groups()
        path = work/file
        if (not path.resolve().is_relative_to(work) or path.resolve()!=path or not path.is_file()
                or path.stat().st_size > 10_000_000):
            continue
        raw = path.read_bytes()
        if text.encode() not in raw.splitlines():
            continue
        p = expected.get(sha(raw))
        if p:
            result.add((p,name))
    return result


def rollout(home, wanted, threads, renders_by_provider, work):
    """Join the output to the exact call. Ignore inherited call IDs and other sessions."""
    copies = {sha(raw.encode()):p for p,raw in renders_by_provider.items()}
    logs = {}
    owners = defaultdict(set)
    for folder in ("sessions", "archived_sessions"):
        for f in (home/folder).rglob("rollout-*.jsonl"):
            with f.open() as stream:
                meta = json.loads(next(stream))["payload"]
                thread = meta["id"]
                if thread not in threads:
                    continue
                if thread in logs:
                    raise ValueError("Ambiguous session history")
                calls = {}
                logs[thread] = records = []
                for line in stream:
                    event = json.loads(line)
                    if event.get("type") != "response_item":
                        continue
                    e = event["payload"]
                    kind = e["type"]
                    cid = e.get("call_id")
                    if not cid or kind not in ("custom_tool_call", "custom_tool_call_output"):
                        continue
                    at = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp()
                    owners[cid].add(thread)
                    if kind == "custom_tool_call":
                        if e.get("name") != "exec":
                            continue
                        cmd = e["input"]
                        calls[cid] = at, cmd
                        names = wanted.intersection(WORD.findall(cmd))
                        if names:
                            records.append((cid, dict(t=at, start=at, kind="input", names=names)))
                    elif cid in calls:
                        start, cmd = calls[cid]
                        content = e.get("output") or ""
                        if isinstance(content, list):
                            content = "\n".join(x.get("text", "") for x in content if isinstance(x, dict))
                        if not isinstance(content, str) or at < start:
                            raise ValueError("Invalid recorded tool output")
                        names = wanted.intersection(WORD.findall(content))
                        shows = set(SHOW.findall(cmd))
                        renders = set(HEADER.findall(content))
                        if not (names or shows or renders):
                            continue
                        records.append((cid, dict(t=at, start=start, kind="output", names=names,
                            local=matching_copies(work,content.splitlines(),copies),
                            prefix=matched_prefix(content, renders_by_provider),
                            shows=shows, renders=renders, declarations=set(STATUS.findall(content)),
                            # Retain only candidate declaration lines, never persist output.
                            lines={s.strip() for s in content.splitlines() if DECL.match(s)})))
    if threads-set(logs):
        raise ValueError("Missing submitter session")
    return {thread:[r for cid,r in records if len(owners[cid]) == 1]
            for thread,records in logs.items()}


def visible(row, env, tokens, lines):
    """Bound by provider publication and consumer submission. No generic output is a read receipt."""
    p = row["provider"]
    flags = set()
    first_input = {}
    for e in sorted(env, key=lambda x:x["t"]):
        if e["t"] >= row["end"]:
            continue
        if e["kind"] == "input":
            for name in e["names"] & tokens:
                first_input[name] = min(first_input.get(name, e["t"]), e["t"])
            continue
        if e["start"] <= row["start"]:
            if e["t"] < row["start"] and any(lines[n] & e["lines"] for n in tokens & e["names"]):
                flags.add("prepublication_line")
            continue
        if p in e["shows"]:
            flags.add("literal_show")
        match = e["names"] & tokens
        if not match:
            continue
        flags.add("name_in_output")
        if p in e["shows"]:
            flags.add("literal_show_and_name")
        for n in match:
            if (p,n) in e.get("local", set()):
                flags.add("labelled_copy")
            if n in e["prefix"].get(p, ()):
                flags.add("exact_render_prefix")
                if p in e["shows"]:
                    flags.add("literal_and_prefix")
                if first_input.get(n, float("inf")) > e["t"]:
                    flags.add("prefix_before_exec_mention")
            if n in e["declarations"]:
                flags.add("declaration_in_output")
            if lines[n] & e["lines"]:
                flags.add("exact_line")
                if p in e["shows"]:
                    flags.add("show_and_exact_line")
                if p in e["renders"]:
                    flags.add("render_and_exact_line")
                if first_input.get(n, float("inf")) > e["t"]:
                    flags.add("exact_before_exec_mention")
    return flags


def prior_files(model, thread, producer, consumer, start, end, aux, names):
    """An offered file can reach an agent before the provider's own proof passes."""
    offers = set()
    flags = set()
    for i, e in enumerate(model.events):
        if i >= end:
            break
        if e["event_type"] != "proof_file":
            continue
        h = e["file_hash"]
        if e["action"] == "offer" and e["agent_id"] == producer:
            offers.add(h)
        if (e["action"] != "read" or h not in offers or e.get("thread_id") != thread
                or e.get("agent_id") != consumer or h not in model.files):
            continue
        text = model.files[h].decode(errors="replace").strip()
        if text and text in aux and names.intersection(DECL.findall(text)):
            flags.add("paired_file")
            if i < start:
                flags.add("paired_prepublication_file")
    return flags


def counts(rows):
    """Count edges and unique consumer goals, allowing different evidence to overlap."""
    flags = sorted(set().union(*(r["flags"] for r in rows)))
    goals = {r["target"] for r in rows}
    result = dict(edges=len(rows), targets=len(goals), evidence={})
    for flag in flags:
        matching = [r for r in rows if flag in r["flags"]]
        result["evidence"][flag] = [len(matching), len({r["target"] for r in matching})]
    return result


def search_gap(rows):
    goals = defaultdict(set)
    for r in rows:
        goals[r["target"]].update(r["flags"])
    outcomes = ["target_provider_hit", "in_window_find", "any_target_find"]
    return dict(Counter(next((tag for tag in outcomes if tag in group), "no_find") for group in goals.values()))


def stages(rows):
    order = ["target_find", "target_get", "other_target", "exact_render_prefix", "show_and_exact_line",
             "exact_line", "paired_prepublication_file", "labelled_copy", "prepublication_line",
             "declaration_in_output", "name_in_output", "unresolved"]
    groups = defaultdict(set)
    for r in rows:
        groups[r["target"]].update(r["flags"])
    return dict(Counter(next((f for f in order if f in group), "unresolved") for group in groups.values()))


def catalog_replay(model, inv, edges, missed):
    """Replay only current generated search, with the accepted inputs available at submission."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]/"regen/v5/work"))
    try:
        from board import Board
    finally:
        sys.path.pop(0)

    # These methods use only the supplied snapshot. Do not create a lock, DB or job directory.
    board = Board.__new__(Board)
    board.inv = inv
    goals = defaultdict(set)
    for e in edges:
        for name in e["helper_names"]:
            goals[e["target"]].add((e["provider"], e["version"], name))
    counts = defaultdict(Counter)
    for t, pairs in goals.items():
        selected = {k:model.selected[k] for k,v in model.current.items() if v["commit"] < model.current[t]["submit"]}
        snapshot = (dict(owners={}, drafts={}), selected)
        target_only = board.find("", target=t, snapshot=snapshot, limit=6)
        names = sorted({name for _,_,name in pairs})
        exact = []
        for begin in range(0, len(names), 32):
            exact.extend(board.find("", target=t, snapshot=snapshot, exact_names=set(names[begin:begin+32])))
        for key, hits in (("statement_only_top6",target_only), ("known_name_catalog",exact)):
            returned = {(h["id"],h["version"],h["name"]) for h in hits if h["state"]=="selected"}
            for group in ["all", "without_strict" if t in missed else "with_strict"]:
                counts[group][key+"_pairs"] += len(pairs & returned)
                counts[group][key+"_goals"] += int(bool(pairs & returned))
        for group in ["all", "without_strict" if t in missed else "with_strict"]:
            counts[group]["goals"] += 1
            counts[group]["pairs"] += len(pairs)
    return dict(counts)


def audit(root, home, groups):
    data = load(root, groups)
    model = Report(**data)
    report = model.run()
    events = model.events
    selected = data["selected"]
    labels = data["groups"].get("both", set())
    if any(e["event_type"] == "selection_committed" and (e["replaced"] or e["removed"]) for e in events):
        raise ValueError("This offline audit requires append-only versions")
    catalog = {p:item["aux"] for p,item in selected.items()}
    catalog.update({"Library_"+_digest(lib):lib["aux"] for item in selected.values() for lib in item.get("libraries", [])})
    index = {p:set(CATALOG.findall(text)) for p,text in catalog.items()}
    lines = defaultdict(set)
    for p, text in catalog.items():
        for line in text.splitlines():
            m = DECL.match(line)
            if m:
                lines[p,m[1]].add(line.strip())
    edges = [r for r in report["flow"] if r["helper_names"]]
    helpers = {n for r in edges for n in r["helper_names"]}
    threads = {model.submitter(r["target"])["thread_id"] for r in edges}
    # Use only the trusted renderer, no imports from the experiment directory.
    inv = Inventory.__new__(Inventory)
    inv.scope = "refine"
    inv.spec = json.loads((root/"task/benchmark.json").read_bytes())
    inv.by_id = data["contracts"]
    rendered = {p:inv.render(p, item).decode() for p,item in selected.items()}
    records = rollout(home, helpers, threads, rendered, data["work"])
    queries = defaultdict(list)
    total = Counter()
    for i,e in enumerate(events):
        k = e["event_type"]
        if k in ("retrieved","worker_handoff","library_read","draft_read","provider_read","provider_updates"):
            total[k] += 1
            if k == "retrieved" and e.get("ranking", "lexical") in ("lexical", "query_first"):
                total["empty_lexical_text"] += int(e["query_hash"] == sha(b""))
                total["lexical"] += 1
            queries[e.get("thread_id")].append((i,k,e))
    rows = []
    for link in edges:
        t,p = link["target"], link["provider"]
        names = set(link["helper_names"])
        start = model.positions[link["publication"]]
        end = model.current[t]["submit"]
        actor = events[end]
        thread = actor["thread_id"]
        row = dict(target=t, provider=p, kind="library" if p.startswith("Library_") else "provider",
                   start=events[start]["utc_ns"]/1e9, end=actor["utc_ns"]/1e9,
                   names=len(names), indexed=len(names & index[p]), hard=t in labels)
        flags = visible(row, records[thread], names, {n:lines[p,n] for n in names})
        flags.update(prior_files(model, thread, link["producer"], link["consumer"], start, end,
                                 catalog[p], names))
        for pos,k,e in queries[thread]:
            if pos >= end or actor.get("agent_id") != e.get("agent_id"):
                continue
            same = t in e["target_ids"]
            if k == "retrieved" and same:
                flags.add("any_target_find")
                if start < pos:
                    flags.add("in_window_find")
            if pos <= start:
                continue
            if k == "retrieved":
                for hit in e["hits"]:
                    if hit["id"] != p or hit.get("version") != link["version"] or hit["state"] != "selected":
                        continue
                    if same:
                        flags.add("target_provider_hit")
                    if hit["name"] in names:
                        flags.add("target_find" if same else "other_target")
                        if same and e.get("ranking","lexical") in ("lexical","query_first"):
                            if e["query_hash"] == sha(hit["name"].encode()):
                                flags.add("exact_name_query")
                            else:
                                flags.add("other_query")
            if k == "library_read" and e["provider"] == p and e["version"] == link["version"]:
                flags.add("target_get" if same else "other_target")
            if k == "worker_handoff" and same:
                for h in e["hints"]:
                    if h["id"] == p and h.get("version") == link["version"]:
                        flags.add("handoff_provider")
                        if h.get("name") in names:
                            flags.add("handoff_name")
        if bool({"target_find","target_get"} & flags) != bool(link["helper_library_reads"]):
            raise ValueError("Drift from strict helper-read audit")
        if not row["indexed"]:
            flags.add("no_catalog_name")
        if {"target_find","target_get"} & flags:
            flags.add("strict")
        row["flags"] = sorted(flags)
        rows.append(row)
    covered = {r["target"] for r in rows if "strict" in r["flags"]}
    unexplained = [r for r in rows if r["target"] not in covered]
    sids = set(selected)
    pool = dict(selected=len(sids), with_aux=sum(bool(catalog[p].strip()) for p in sids),
                with_libraries=sum(bool(item.get("libraries")) for item in selected.values()),
                libraries=len(catalog)-len(sids), ordinary_declarations=sum(len(CATALOG.findall(catalog[p])) for p in sids),
                library_declarations=sum(len(CATALOG.findall(catalog[p])) for p in catalog.keys()-sids))
    output = dict(pool=pool,run=data["provenance"]["run"], timeline=data["provenance"]["timeline"],
                  sessions=len(threads), calls=dict(total), all=counts(rows),
                  helper_edges_by_kind={k:counts([r for r in rows if r["kind"]==k])
                                        for k in ("provider","library")},
                  without_strict=counts(unexplained), stages=stages(rows),
                  missing_hard=counts([r for r in unexplained if r["hard"]]),
                  unindexed_names=sum(r["names"]-r["indexed"] for r in rows),
                  edge_name_pairs=sum(r["names"] for r in rows))
    output["no_strict_search_funnel"] = search_gap(unexplained)
    output["current_catalog_replay"] = catalog_replay(model, inv, edges, {r["target"] for r in unexplained})
    return output,rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--groups", type=Path)
    parser.add_argument("--home", type=Path, required=True, help="Dedicated campaign .codex directory")
    parser.add_argument("--details", type=Path, help="New private file, IDs and flags only")
    args = parser.parse_args()
    summary, rows = audit(args.root, args.home, args.groups)
    if args.details:
        with args.details.open("x") as f:
            for row in rows:
                print(json.dumps(row,sort_keys=True),file=f)
    print(json.dumps(summary,indent=2,sort_keys=True))
