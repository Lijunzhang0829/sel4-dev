"""Static audit of auxiliary lemma reach and textual similarity in the final selection.

Run with python3 docs/pm-v5/reuse-20261226/abstraction.py. Only the two
abstraction.{csv,json} files are written. No solver, model or transcript is used.
"""

from collections import Counter, defaultdict
import csv
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re


OUT = Path(__file__).resolve().parent
RUN = OUT.parents[2] / "reports/proofmason-refine-reuse-a6-auto-8h-20261226-001"
WORD = re.compile(r"[\w']+")
TOKENS = re.compile(r'''"(?:\\.|[^"\\])*"|\\<[^>]*>|[\w']+|[^\s]''', re.S)
COMMAND = re.compile(
    r"(?m)^[ \t]*(lemma|theorem|corollary|lemmas|definition|abbreviation|context|"
    r"end|declare|locale|interpretation)\b"
)
HELPERS = {"lemma", "theorem", "corollary"}
PROOF = {"proof", "apply", "by", "using", "unfolding"}


def read(path):
    return json.loads((RUN / path).read_text(encoding="utf-8"))


def clean(text):
    while True:
        text, n = re.subn(r"\(\*(?:(?!\(\*|\*\)).)*\*\)", " ", text, flags=re.S)
        if not n:
            return text


def declarations(text):
    """Same command boundaries and quoted-string treatment as local.py."""
    text = clean(text)
    commands = list(COMMAND.finditer(text))
    for i, m in enumerate(commands):
        if m[1] not in HELPERS | {"lemmas", "definition", "abbreviation"}:
            continue
        end = commands[i+1].start() if i+1 < len(commands) else None
        part = text[m.end():end].strip()
        name = WORD.match(part)
        if name:
            yield m[1], name[0], tuple(TOKENS.findall(part[name.end():]))


def library_id(lib):
    encoded = json.dumps(lib, sort_keys=True, ensure_ascii=False).encode()
    return "Library_" + hashlib.sha256(encoded).hexdigest()


def timing(selected):
    jobs, accepted, submitted = {}, {}, {}
    with (RUN / "log/timeline.jsonl").open(encoding="utf-8") as f:
        for line in f:
            if "job_submitted" not in line and "selection_committed" not in line:
                continue
            e = json.loads(line)
            if e["event_type"] == "job_submitted":
                jobs[e["job_id"]] = e["utc_ns"]
            if e["event_type"] == "selection_committed":
                for t in e["added"] + e["replaced"]:
                    accepted[t] = e["utc_ns"]
                    submitted[t] = jobs[e["job_id"]]
    assert set(accepted) == set(selected)
    return accepted, submitted


def normalized(statement, proof, local):
    """Replace file-local names by order of first mention, preserving repeats."""
    seen = {}

    def replace(m):
        name = m[0]
        if name in local:
            return seen.setdefault(name, "_HELPER" + str(len(seen)))
        if name.endswith("_def") and name[:-4] in local:
            return seen.setdefault(name[:-4], "_HELPER" + str(len(seen))) + "_def"
        return name

    return tuple(WORD.sub(replace, token) for token in statement + proof)


def joined(ids):
    return "|".join(sorted(ids))


def summarize(rows, providers):
    group = [row for row in rows if row["provider"] in providers]
    result = {
        "providers": len(providers),
        "with_helpers": len({r["provider"] for r in group}),
        "helpers": len(group),
        "internal_only_among_unmentioned": sum(
            r["consumer_count"] == 0 and r["internal_count"] > 0 for r in group
        ),
    }
    result["statement_context"] = {}
    for label in ("local", "imported", "none"):
        subset = [r for r in group if r["statement_context"]==label]
        result["statement_context"][label] = dict(
            helpers=len(subset), shared=sum(r["consumer_count"]>=2 for r in subset),
            shared_later=sum(r["later_consumer_count"]>=2 for r in subset))
    for field in ("consumer", "direct_consumer", "later_consumer", "later_direct_consumer", "owner"):
        values = [r[field + "_count"] for r in group]
        result[field] = {
            "at_least_one": sum(n >= 1 for n in values),
            "at_least_two": sum(n >= 2 for n in values),
            "histogram": dict(sorted(Counter(values).items())),
        }
    for field in ("same_statement", "exact", "normalized"):
        result[field + "_other_kind"] = sum(bool(r[field + "_matches"]) for r in group)
    result["top_consumers"] = [
        {k: r[k] for k in ("provider", "name", "consumer_count", "direct_consumer_count",
                           "later_consumer_count", "owner_count")}
        for r in sorted(group, key=lambda r: (-r["consumer_count"], r["provider"], r["name"]))[:10]
    ]
    return result


def main():
    selected = read("work/state/refine/selected.json")
    owners = read("work/state/refine/board.json")["owners"]
    targets = {c["id"]: c["name"] for c in read("task/benchmark.json")["contracts"]}
    accepted, submitted = timing(selected)
    libraries, imports = {}, {}
    for t, item in selected.items():
        imports[t] = set(item["imports"])
        for lib in item.get("libraries", []):
            p = library_id(lib)
            libraries[p] = lib
            imports[p] = set(lib["imports"])
            imports[t].add(p)
            accepted[p] = min(accepted.get(p, accepted[t]), accepted[t])

    @lru_cache(None)
    def closure(t):
        return imports[t].union(*(closure(p) for p in imports[t]))

    local, names, records = defaultdict(set), defaultdict(set), {}
    definitions = defaultdict(set)
    for p, item in {**selected, **libraries}.items():
        if p in selected:
            local[p].add(targets[p])
        for kind, name, tokens in declarations(item["aux"]):
            local[p].add(name)
            if kind in {"definition", "abbreviation"}:
                definitions[p].add(name)
            if kind in HELPERS:
                i = next(i for i, tok in enumerate(tokens) if tok in PROOF)
                assert (p, name) not in records
                names[p].add(name)
                records[p, name] = (tokens[:i], tokens[i:])

    # Explicit names in contract code only. Library descriptors embedded in
    # selected.json are never scanned as if they were the contract's proof.
    consumers, ambiguous, internal = defaultdict(set), defaultdict(set), defaultdict(set)
    for t, item in selected.items():
        words = set(WORD.findall(clean(item["aux"] + "\n" + item["proof"]))) - local[t]
        candidates = defaultdict(set)
        for p in closure(t):
            for n in words & names[p]:
                candidates[n].add(p)
        for n, ps in candidates.items():
            for p in ps:
                (consumers if len(ps) == 1 else ambiguous)[p, n].add(t)

    signatures = {}
    indexes = {key: defaultdict(list) for key in ("same_statement", "exact", "normalized")}
    for (p, name), (statement, proof) in records.items():
        for n in (set(WORD.findall(" ".join(proof))) & names[p]) - {name}:
            internal[p, n].add(name)
        signatures[p, name] = {
            "same_statement": statement,
            "exact": (statement, proof),
            "normalized": normalized(statement, proof, local[p]),
        }
        for key, value in signatures[p, name].items():
            indexes[key][value].append((p, name))

    rows = []
    for p, n in sorted(records):
        # This approximates lexical coupling, not Isabelle name resolution.
        words = set(WORD.findall(" ".join(records[p,n][0])))
        local_def = definitions[p] & words
        imported_def = set().union(*(definitions[k] for k in closure(p))) & words
        use = consumers[p, n]
        direct = {t for t in use if p in imports[t]}
        later = {t for t in use if accepted[p] < submitted[t]}
        row = {
            "provider": p, "name": n,
            "provider_kind": "library" if p in libraries else "contract",
            "provider_owner": owners.get(p, ""),
            "statement_context":"local" if local_def else "imported" if imported_def else "none",
            "statement_local_names":joined(local_def),
            "statement_imported_names":joined(imported_def),
            "import_count": len(imports[p]),
            "library_arch": int(libraries[p]["arch"]) if p in libraries else "",
            "statement_tokens": len(records[p, n][0]), "proof_tokens": len(records[p, n][1]),
        }
        for key, ids in [
            ("consumer", use), ("direct_consumer", direct), ("later_consumer", later),
            ("later_direct_consumer", later & direct), ("owner", {owners[t] for t in use}),
            ("internal", internal[p, n]), ("ambiguous", ambiguous[p, n]),
        ]:
            row[key + "_ids"] = joined(ids)
            row[key + "_count"] = len(ids)
        for key, value in signatures[p, n].items():
            row[key + "_matches"] = joined(
                q + "." + m for q, m in indexes[key][value] if (q in libraries) != (p in libraries)
            )
        rows.append(row)

    assert len(rows) == len({(r["provider"], r["name"]) for r in rows})
    result = {
        "run": RUN.name,
        "scope": {
            "consumer": "Distinct final contract IDs with an unambiguous name in aux or proof, via direct or transitive imports. Local shadows excluded.",
            "direct": "Consumer explicitly imports the provider or includes its library descriptor.",
            "later": "Provider final commit precedes consumer final submission. Library time uses earliest final commit among contracts embedding that descriptor.",
            "owner": "Distinct final board owners of consumer contracts.",
            "internal": "Other helper proofs of the same provider mentioning the name. Excludes the main contract proof.",
            "matches": "Opposite provider kind only. Exact = statement and proof tokens excluding declaration name and comments. Normalized replaces locally declared names and corresponding _def references by order of first appearance.",
            "statement_context": "A statement token matches a generated definition or abbreviation in the same file (local), only via imports (imported), or neither (none).",
            "limits": "Textual proxies only. No theorem dependency resolution, implicit automation, semantic equivalence, attribution or cost inference. ID lists use |.",
        },
        "arch_libraries": sum(bool(lib["arch"]) for lib in libraries.values()),
        "ambiguous_target_names": sorted({(t, n) for (_, n), ts in ambiguous.items() for t in ts}),
        "library": summarize(rows, libraries),
        "contract": summarize(rows, selected),
        "library_no_target_imports": summarize(rows, {p for p in libraries if not imports[p]}),
        "library_with_target_imports": summarize(rows, {p for p in libraries if imports[p]}),
    }
    with (OUT / "abstraction.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    (OUT / "abstraction.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
