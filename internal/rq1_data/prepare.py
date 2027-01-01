"""Freeze independent proof-free RQ1 inputs. Run at repository root."""
import base64
import hashlib
import json
import re
import shutil
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path("reports/pm-internal/rq1-data")
IN = ROOT / "private"
OUT = ROOT / "public"
LOG = ROOT / "evidence"
REF = Path("reports/proofmason-refine-cost-a6-auto-8h-20261229-001/task/benchmark.json")


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def sel4(name, source, count, digest):
    check(sha(source) == digest, "changed " + name)
    data = json.loads(source.read_bytes())
    cs = data["contracts"]
    check(len(cs) == count, name)
    check(set(data) == {"base_import", "benchmark_id", "contracts", "source_sha256"}, "unexpected metadata")
    for row in cs:
        check(set(row) == {"id", "source_id", "name", "statement", "context"}, row["id"])
        check(re.match(r"^(lemma|theorem)\b", row["statement"]), row["id"])
        check(not re.search(r"(?m)^\s*(apply|proof|by|oops|sorry|done)\b", row["statement"]), row["id"])
    for field in ("id", "source_id"):
        check(len(set(c[field] for c in cs)) == count, field)
    if name == "crefine":
        src = IN / "crefine-source.json"
        check(sha(src) == "fe859a91893287913ac5fc7e8d1fac7c273c5da23d4826b81204a0bd968ccbee", "CRefine source")
        original = json.loads(src.read_bytes())
        check(original["base_import"] == data["base_import"], "parent")
        check([{k: c[k] for k in cs[0]} for c in original["contracts"]] == cs, "CRefine variant")
    dest = OUT / name
    dest.mkdir(exist_ok=True)
    shutil.copyfile(source, dest / "benchmark.json")
    return dict(targets=count, parent=data["base_import"], sha256=digest,
                duplicate_names=[k for k,v in Counter(c["name"] for c in cs).items() if v>1])


def hunt():
    src = IN / "initial.mg"
    check(sha(src) == "f4a60c3e17c4bb31c1126b3d8f29325b59e7220330d763a8f44935114603bb4b", "AlgTop source")
    full = src.read_text()
    bg, body = full.split("Section AlgTop.")
    dest = OUT / "agent-hunt"
    dest.mkdir(exist_ok=True)
    # Omit the old wallet and sandbox comments. Preserve background facts as supplied.
    bg = bg[bg.index("(* Parameter Eps_i"):]
    tokens = list(zip(re.findall(r"(?m)^\(\*\* Bounty (\d+) ", body), re.findall(r"(?m)^Theorem\s+(\S+)", body), strict=True))
    prices = {key: int(price) for price,key in tokens}
    check(len(prices) == len(tokens) == 393 and sum(prices.values()) == 45150, "bounties")
    clean = re.sub(r"\(\*.*?\*\)", " ", body, flags=re.S)
    check("(*" not in clean and "*)" not in clean, "comments")
    pieces = re.split(r"(?m)^(?=Theorem |Definition )", clean)
    check(not pieces[0].strip(), "preamble")
    template = ["Section AlgTop."]
    goals = []
    definitions = 0
    for i, piece in enumerate(pieces[1:], 1):
        piece = piece.strip()
        if piece.startswith("Definition "):
            definitions += 1
            template.append(piece)
            continue
        key = piece.split()[1]
        if i != len(pieces)-1:
            check(piece.endswith("admit.\nAdmitted."), key)
            piece = piece.removesuffix("admit.\nAdmitted.").strip()
        check(piece.endswith(".") and not re.search(r"\b(admit|Admitted|Qed|Axiom)\b", piece), key)
        gid = f"m{len(goals)+1:04}"
        template.extend([piece, f"(** RQ1 {gid} **)"])
        goals.append(dict(id=gid, name=key, statement=piece, bounty=prices[key], declaration=i))
    check(definitions == 230 and [g["name"] for g in goals] == list(prices), "AlgTop coverage")
    (dest / "background.mg").write_text(bg)
    (dest / "AlgTop.mg.in").write_text("\n\n".join(template) + "\n\nEnd AlgTop.\n")
    save(dest / "benchmark.json", dict(contracts=goals, definitions=definitions, source_sha256=sha(src)))
    # Only for type-checking all fixed statements. Never provide this to the model.
    skeleton = bg + (dest / "AlgTop.mg.in").read_text()
    validation = re.sub(r"\(\*\* RQ1 m\d+ \*\*\)", "admit.\nAdmitted.", skeleton)
    (IN / "check.mg").write_text(validation)
    (IN / "invalid.mg").write_text(validation.replace(goals[-1]["statement"],
                                                      "Theorem broken : rq1_missing_constant.", 1))
    return dict(targets=len(goals), definitions=definitions, bounties=sum(prices.values()),
                source_commit="d1b798606a3bd840e48ea6d48ca4a9b85da06dc1", source_sha256=sha(src),
                checker_commit="fd2ca30efb07fdd643e495ba54ee6672482757a8", checker_sha256=sha(IN/"megalodon"))


def theories():
    grouped = defaultdict(list)
    for row in (IN / "spans64.tsv").read_text().splitlines():
        f, cmd, tag, pos, size, encoded = row.split("\t")
        if cmd != "-":
            grouped[f].append((cmd, tag, int(pos), int(size), base64.b64decode(encoded).decode()))
    result = {}
    for name, prefix, total in [("cisc", "CISC-Kernel", 130), ("echronos", "echronos-proofs", 212)]:
        dest = OUT / name
        base = IN / prefix
        goals, aborted, answers = [], [], {}
        for f, rows in grouped.items():
            if not f.startswith(prefix + "/"):
                continue
            path = Path(f).relative_to(prefix)
            raw = (IN / f).read_text()
            check(raw.isascii() or all(ord(ch) < 65536 for ch in raw), f)
            template = []
            i = 0
            while i < len(rows):
                cmd, tag, start, size, clean = rows[i]
                check(raw[start:start+size].lstrip().startswith(cmd), (f, start, cmd))
                if cmd not in ("lemma", "theorem", "schematic_goal"):
                    if cmd not in ("text","text_raw","section","subsection","subsubsection"):
                        template.append(clean.strip())
                    i += 1
                    continue
                j = i+1
                while j < len(rows) and rows[j][1] == "proof":
                    j += 1
                last = rows[j-1][0]
                check(j > i+1 and last in ("by","done","qed",".","oops"), (f, i, last))
                info = dict(file=str(path), line=raw.count("\n",0,start)+1, command=cmd)
                if last == "oops":
                    aborted.append(info)
                else:
                    gid = f"t{len(goals)+1:04}"
                    goals.append(dict(id=gid, statement=clean.strip(), **info))
                    template.extend([clean.strip(), f"(* RQ1 {gid} *)"])
                    answers[gid] = raw[rows[i+1][2]:rows[j-1][2]+rows[j-1][3]]
                i = j
            target = dest / "tree" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("\n\n".join(template)+"\n")
        check(len(goals) == total and len(aborted) == (3 if name=="echronos" else 0), (name,len(goals),aborted))
        if name == "echronos":
            shutil.copytree(base/"lib",dest/"tree/lib",dirs_exist_ok=True)
            shutil.copyfile(base/"LICENSE_BSD2.txt",dest/"LICENSE_BSD2.txt")
            root = (base/"verif/ROOT").read_text().split("session sched_prop_final_skip")[0]
            (dest/"tree/verif/ROOT").write_text(root)
        else:
            (dest/"tree/ROOT").write_text((base/"ROOT").read_text().split("  document_files")[0])
        save(dest/"benchmark.json",dict(contracts=goals, excluded=aborted))
        save(IN/(name+"-reference.json"),answers)
        result[name] = dict(targets=len(goals), kinds=Counter(g["command"] for g in goals), excluded=aborted)
    return result


if __name__ == "__main__":
    summary = dict(refine=sel4("refine", REF, 287, "0041459ac815ae5a604a79659109c180af18bc62a200326efaf225b8b40184e6"),
                   crefine=sel4("crefine", IN/"crefine.json", 309, "a9ad3737fe8f0de9bb41b83921b20e8c9d344f39e4be966c04e5f6f11230fa5e"))
    summary["agent-hunt"] = hunt()
    summary.update(theories())
    save(LOG/"summary.json",summary)
    save(LOG/"manifest.json",{str(p.relative_to(OUT)):sha(p) for p in sorted(OUT.rglob("*")) if p.is_file()})
    print({k:v["targets"] for k,v in summary.items()})
