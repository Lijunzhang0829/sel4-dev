"""Offline audit of archived query coverage. No checker or proof script runs."""
import argparse
import csv
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from time import perf_counter

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
STAGE = ROOT / "reports/proofmason-refine-reuse-a6-auto-8h-20261226-001"
sys.path.insert(0, str(ROOT))
from regen.v5.work import foundation, prepare_facts
from regen.v5.work.usage_examples import mask_syntax


THM = re.compile(r"thm\s+[\w'.]+(?:\s+[\w'.]+)*")
BY_NAME = re.compile(r'find_theorems\s+(?:\(\d+\)\s+)?name:\s*(?:"[\w\'.]+"|[\w\'.]+)')
UNKNOWN = re.compile(r'^PROBE_ERROR Undefined fact: "([^"]+)" \(line (\d+)', re.M)
LOCAL = re.compile(r"\b(?:assumes?|have|hence)\s+([A-Za-z][\w']*)\s*:")
CALL = re.compile(r"\b(?:using|from|with|rule|OF)\s+([A-Za-z][\w']*)(?![\w'.])")
BLOCK = re.compile(r"\b(?:lemma|theorem|corollary|qed|next|subgoal|done)\b")


def archive_key(stage):
    """Rebuild the foundation key from hashes recorded before model access."""
    meta = json.loads((stage / "log/environment-manifest.json").read_bytes())
    manifest = meta["files"]
    files = {"export": prepare_facts.sha(prepare_facts.HERE / "export_facts.ML"),
             "isabelle": manifest["/workspace/verification/isabelle/bin/isabelle"]}
    for key, value in manifest.items():
        if key.startswith("/semantic-base/") and key.endswith((".thy", "/ROOT")):
            files["semantic/" + key.removeprefix("/semantic-base/")] = value
        elif key.startswith("/parent-heaps/"):
            files["heaps/" + key.removeprefix("/parent-heaps/")] = value
    key = dict(image=meta["image_digest"], arch="ARM", schema=foundation.SCHEMA, files=files)
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()


def load(stage):
    """Find submissions of accepted versions. Fail closed for replacements."""
    jobs, runs, submits, waits, queries = {}, {}, {}, {}, []
    seen = set()
    with (stage / "log/timeline.jsonl").open() as f:
        for e in map(json.loads, f):
            kind = e["event_type"]
            if e["event_id"] in seen:
                raise ValueError("duplicate event")
            seen.add(e["event_id"])
            if kind == "job_submitted":
                jobs[e["job_id"]] = e
            elif kind == "native_started":
                runs[e["native_run_id"]] = e["job_id"]
            elif kind == "selection_committed":
                job = jobs[runs[e["native_run_id"]]]
                if e["removed"] or e["replaced"] or not set(e["added"]) <= set(job["target_ids"]):
                    raise ValueError("requires an append-only campaign with submission witnesses")
                submits.update((t, job) for t in e["added"])
            elif kind == "probe_acquired":
                waits[e["probe_id"]] = e["wait_seconds"]
            elif kind == "probe_finished" and e["probe_purpose"] == "query":
                queries.append(e)
    return submits, waits, queries


def request(stage, e):
    """Accept only complete literal-name scripts with the known Arch context."""
    path = stage / "work" / e["diagnostic"]
    raw = (path.parent / "input").read_bytes()
    if raw[:32].decode() != e["probe_id"] or raw[34:].count(b"\x01") != e["prefix_segments"]:
        raise ValueError("input identity or segment count mismatch")
    if raw[33:34] != b"1" or e["prefix_segments"]:
        return "context", [], ""
    lines = [(i, line.strip()) for i, line in enumerate(raw[34:].decode().splitlines(), 1) if line.strip()]
    if lines and lines[0][1] == "context begin interpretation Arch ." and lines[-1][1] == "end":
        lines = lines[1:-1]
    if lines and all(THM.fullmatch(line) for _, line in lines):
        return "thm", [(i, n) for i, line in lines for n in line.split()[1:]], path.read_text()
    if lines and all(THM.fullmatch(line) or BY_NAME.fullmatch(line) for _, line in lines):
        return "name_search", [], ""
    return "other", [], ""


def resolve(db, names):
    # Read complete bindings. Command-line previews can be shorter.
    out = []
    for _, name in names:
        row = foundation.resolve(db, name)
        out.append(row["body"] if row is not None else None)
    return out


def compare(names, output, status, bodies):
    """A native error can only witness the first bad name and preceding commands."""
    head, rest = output.split("\n", 1)
    if not head.startswith("PROBE_BODY "):
        raise ValueError("unexpected output framing")
    first = next((i for i, body in enumerate(bodies) if body is None), len(names))
    missing = names[first][1] if first < len(names) else ""
    observed = ""
    after = 0
    if status == "finished":
        expected = rest.split("PROBE_FINISHED\n")[0]
        n = len(names)
    else:
        error = UNKNOWN.search(rest)
        if not error:
            raise ValueError("unexpected simple thm error")
        observed, line = error[1], int(error[2])
        n = next(i for i, (j, _) in enumerate(names) if j == line)
        failure = names.index((line, observed))
        after = sum(b is not None for b in bodies[failure+1:])
        expected = rest[:error.start()]
    exact = expected.split() == " ".join(x or "" for x in bodies[:n]).split()
    return dict(resolved=sum(b is not None for b in bodies), first_unknown=missing,
                native_unknown=observed, match_first=int(missing == observed),
                compared_names=n, text_match=int(exact and first >= n),
                resolved_after_unknown=after)


def final_names(item):
    """Syntactic witnesses only. Skip quotes, comments, declaration heads and local shadows."""
    fields = [mask_syntax(item[k])[0] for k in ("aux", "proof")]
    local = set()
    for field in fields:
        for block in BLOCK.split(field):
            first = {}
            for match in LOCAL.finditer(block):
                first.setdefault(match[1], match.end())
            for m in CALL.finditer(block):
                if first.get(m[1], len(block)) <= m.start():
                    local.add(m[1])
    text = "\n".join(fields)
    bound = set(re.findall(r"\b([\w']+)\s*(?:\[[^\]\n]*\]\s*)?:", text))
    words = set(re.findall(r"(?<![\w'.?])[A-Za-z][\w']*(?:\.[A-Za-z][\w']*)*", text))
    return words - bound, local


def totals(rows):
    return dict(count=len(rows), targets=len({r["target"] for r in rows}),
                service_seconds=round(sum(r["service_seconds"] for r in rows), 3),
                wait_seconds=round(sum(r["wait_seconds"] for r in rows), 3))


def cohort(rows, targets):
    exact = [r for r in rows if r["category"] == "thm"]
    pos = [r for r in exact if r["status"] == "finished"]
    neg = [r for r in exact if r["status"] == "error"]
    diagnostics = [r for r in rows if r.get("diagnostic_name")]
    return dict(
        queries=totals(rows), categories=dict(Counter(r["category"] for r in rows)),
        arch_diagnostics=dict(undefined=len(diagnostics),
                               unresolved=sum(r["unresolved"] for r in diagnostics),
                               abbreviations=sum(r["symbol_kind"] == "abbreviation" for r in diagnostics),
                               alternatives=sum(bool(r["alternatives"]) for r in diagnostics),
                               overlap=sum(bool(r["alternatives"]) and r["symbol_kind"] == "abbreviation"
                                           for r in diagnostics)),
        name_syntax_only=totals([r for r in rows if r["category"] in ("thm", "name_search")]),
        literal_thm=totals(exact), finished=totals(pos),
        all_requested=sum(r["requested"] for r in exact),
        all_resolved=sum(r["resolved"] for r in exact),
        positive_names=sum(r["requested"] for r in pos), positive_resolved=sum(r["resolved"] for r in pos),
        positive_all_found=sum(r["match_first"] for r in pos),
        positive_all_printed_text_matches=sum(r["text_match"] for r in pos),
        errors=totals(neg), error_first_missing_matches=sum(r["match_first"] for r in neg),
        first_missing_stem_kind=dict(Counter(r.get("symbol_kind") or "unknown" for r in neg)),
        first_missing_with_alternative=sum(bool(r.get("alternatives")) for r in neg),
        errors_with_preceding_output=sum(bool(r["compared_names"]) for r in neg),
        preceding_output_matches=sum(r["text_match"] for r in neg if r["compared_names"]),
        errors_with_resolved_later_names=sum(bool(r["resolved_after_unknown"]) for r in neg),
        resolved_later_names=sum(r["resolved_after_unknown"] for r in neg),
        accepted_targets=len(targets),
        with_base_name_witness=sum(bool(t["base_names"]) for t in targets),
        with_local_name_witness=sum(bool(t["local_names"]) for t in targets),
        with_both=sum(bool(t["base_names"] and t["local_names"]) for t in targets),
    )


def analyze(stage, db, hard):
    submits, waits, queries = load(stage)
    selected = json.loads((stage / "log/cutoff/selected.json").read_bytes())
    if submits.keys() != selected.keys() or not hard <= selected.keys():
        raise ValueError("missing target or submission")
    finals = {t: final_names(v) for t, v in selected.items()}
    witnesses = defaultdict(set)
    rows, elapsed = [], 0.0
    for e in queries:
        if e["status"] == "service_lost":
            continue
        category, names, output = request(stage, e)
        target = e["logical_target"]
        row = dict(probe_id=e["probe_id"], target=target, high_probe=int(target in hard),
                   category=category, status=e["status"], service_seconds=e["seconds"],
                   wait_seconds=waits[e["probe_id"]], requested=len(names))
        # A diagnostic name can be checked in the initial Arch context even when
        # its enclosing script is outside the literal-name subset.
        if e["status"] == "error" and category != "context":
            error = UNKNOWN.search(output or (stage / "work" / e["diagnostic"]).read_text())
            if error:
                hint = foundation.hints(db, error[1])
                row.update(diagnostic_name=error[1], unresolved=int(foundation.resolve(db, error[1]) is None),
                           symbol_kind=hint["symbol_kind"], alternatives="|".join(hint["alternatives"]))
        if category == "thm":
            start = perf_counter()
            bodies = resolve(db, names)
            elapsed += perf_counter() - start
            row.update(compare(names, output, e["status"], bodies))
            job = submits[target]
            if (e["status"] == "finished" and row["text_match"] and e["thread_id"]
                    and job["thread_id"] == e["thread_id"] and e["monotonic_ns"] < job["monotonic_ns"]):
                cited = finals[target][0].intersection(name for _, name in names)
                witnesses[target].update(cited)
                row["accepted_name_overlap"] = "|".join(sorted(cited))
        rows.append(row)
    targets = [dict(target=t, high_probe=int(t in hard), base_names="|".join(sorted(witnesses[t])),
                    local_names="|".join(sorted(finals[t][1]))) for t in sorted(selected)]
    result = dict(discarded_service_lost=len(queries) - len(rows), sql_seconds=round(elapsed, 6),
                  all=cohort(rows, targets), high_probe=cohort([r for r in rows if r["high_probe"]],
                                                              [t for t in targets if t["high_probe"]]))
    return result, rows, targets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, required=True)
    parser.add_argument("--stage", type=Path, default=STAGE)
    parser.add_argument("--out", type=Path, default=HERE)
    args = parser.parse_args()
    groups = json.loads((HERE.parent / "reuse-audit/historical_groups.json").read_bytes())
    if prepare_facts.sha(args.stage / "task/benchmark.json") != groups["benchmark_sha256"]:
        raise ValueError("historical cohort belongs to another benchmark")
    db = foundation.connect(args.index, archive_key(args.stage))
    try:
        metadata = dict(db.execute("SELECT key,value FROM metadata"))
        result, rows, targets = analyze(args.stage, db, set(groups["groups"]["high_probe"]))
    finally:
        db.close()
    result.update(stage=args.stage.name, timeline_sha256=prepare_facts.sha(args.stage / "log/timeline.jsonl"),
                  index_sha256=prepare_facts.sha(args.index), schema=metadata["schema"],
                  environment=metadata["environment"])
    args.out.mkdir(parents=True, exist_ok=True)
    for key, data in [("queries", rows), ("targets", targets)]:
        with (args.out / f"replay-{key}.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, list(dict.fromkeys(k for r in data for k in r)), lineterminator="\n")
            writer.writeheader()
            writer.writerows(data)
    text = json.dumps(result, indent=2)
    (args.out / "replay-summary.json").write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
