"""Compare archived Refine source versions. No prover calls or model inference.

Run from the repository root with python3 -B docs/pm-v5/substitution/history.py.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
RUN = "proofmason-refine-reuse-a6-auto-8h-20261226-001"
sys.path.insert(0, str(ROOT))
from regen.v5.work.usage_examples import mask_syntax, _references

# The declaration key includes the name, statement and explicit premises.
HEAD = re.compile(r"(?m)^[ \t]*(?:(lemma|theorem|corollary)\s+([\w']+)(?![\w'])|(?:lemmas|definition|abbreviation|context|end)\b)")
COMMAND = re.compile(
    r"(?<![\w'.?])(?:apply|apply_end|by|proof|qed|using|unfolding|from|with|note|supply|"
    r"done|prefer|defer|subgoal|next|then|also|finally|moreover|ultimately|case|fix|assume|"
    r"presume|have|show|thus|hence|obtain|let|define|consider|including|include|interpret)(?![\w'.:])")
FAIL = re.compile(r'^At command "([^"]+)" \(line (\d+) of "input"\)$', re.M)
BIND = re.compile(r"(?<![\w'.])([\w']+)\s*(?:\[[^\]\n]*\]\s*)?:(?!=)")
# These can name tactics or attributes as well as Arch facts.
AMBIGUOUS = set("split subst cong cases step sym ext".split())


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(data):
    return sha256(data).hexdigest()


def fp(data):
    return digest(json.dumps(data, sort_keys=True, ensure_ascii=False).encode())


def norm(text):
    return " ".join(text.split())


def csv_save(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def base_facts(path, audit):
    require(digest(path.read_bytes()) == audit["index_sha256"], "Unexpected Arch index")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
        require(dict(con.execute("SELECT * FROM metadata"))["environment"] == audit["environment"],
                "Arch environment mismatch")
        return dict(con.execute("SELECT name,canonical FROM aliases a JOIN entries e ON e.id=a.entry "
                                "WHERE a.kind='fact'"))


def read_probe(stage, e):
    pid = e["probe_id"]
    require(re.fullmatch("[a-f0-9]{32}", pid) and e["lane"] in {"probe", "probe-long"}, "Probe path")
    path = stage / "work/state" / e["lane"] / pid
    raw = (path / "input").read_bytes()
    *parts, body = raw[34:].decode().split("\1")
    ctx = chr(raw[33])
    require(raw[:32].decode() == pid and fp([ctx, parts, body]) == e["request_hash"]
            and fp([ctx, parts]) == e["context_hash"], "Probe fingerprint mismatch")
    return body, (path / "diagnostic.log").read_text()


@dataclass
class Unit:
    name: str
    statement: str
    text: str
    # Tuples hold command, line, printable text, name map and source offsets.
    steps: list
    field: str

    def bindings(self):
        return {word:k for step in self.steps for word,k in step[3].items()}

    def refs(self):
        return set(self.bindings().values())


def parse(body, field, base, wanted, external, offset=0):
    """Conservative lexical pass restricted to named top-level declarations."""
    code, display = mask_syntax(body, keep_cartouches=True)
    heads = list(HEAD.finditer(code))
    result = {}
    for i, head in enumerate(heads):
        name = head[2]
        if not name:
            continue
        start = head.start()
        end = heads[i+1].start() if i+1 < len(heads) else len(body)
        src = code[start:end]
        raw = display[start:end]
        commands = list(COMMAND.finditer(src))
        if not commands:
            continue
        bound = set(BIND.findall(src))
        names = defaultdict(dict)
        for q, short, pos, cmd in _references(src, wanted, bound):
            word = (q + "." if q else "") + short
            if short in external and not q:
                names[cmd][word] = external[short]
            elif word in base and word not in AMBIGUOUS:
                names[cmd][word] = base[word]
        steps = []
        line = offset + body.count("\n", 0, start) + 1
        for j, m in enumerate(commands):
            stop = commands[j+1].start() if j+1 < len(commands) else len(raw)
            steps.append((m[0], line + raw.count("\n", 0, m.start()), norm(raw[m.start():stop]), names[m.start()], start+m.start(), start+stop))
        st = norm(raw[:commands[0].start()])
        if st in result:
            result[st] = None
        else:
            result[st] = Unit(name, st, src, steps, field)
    return {k:v for k,v in result.items() if v is not None}


def references(sel, bench):
    def decls(aux):
        return {m[2] for m in HEAD.finditer(mask_syntax(aux)[0]) if m[2]}

    sources = {t: decls(v["aux"]) | {bench[t]["name"]} for t,v in sel.items()}
    edges = {t:set(v["imports"]) for t,v in sel.items()}
    for t,v in sel.items():
        for lib in v.get("libraries", ()):
            p = "Library_" + fp(lib)
            edges[t].add(p)
            edges[p] = set(lib["imports"])
            sources[p] = decls(lib["aux"])
    def visible(providers, local=()):
        owners = defaultdict(set)
        seen = set()
        todo = list(providers)
        while todo:
            p = todo.pop()
            if p not in seen:
                seen.add(p)
                todo.extend(edges[p])
                for n in sources[p]:
                    owners[n].add(p)
        return {n:"generated/" + next(iter(ids)) + "/" + n for n, ids in owners.items()
                if len(ids)==1 and n not in local}
    return sources, edges, visible


def changed_names(left, right, seen):
    """Exclude unchanged spellings also when a raw probe lacks recorded imports."""
    absent = set(left.values()) - set(right.values())
    return {key for name, key in left.items() if key in absent and not re.search(
        r"(?<![\w'.])" + re.escape(name) + r"(?![\w'.])", seen)}


def single_change(old, new):
    """Require distinct catalog entries to exclude mere changes in qualification."""
    for a, x in old[3].items():
        for b, y in new[3].items():
            if a == b or x == y:
                continue
            pattern = re.compile(r"(?<![\w'.])" + re.escape(a) + r"(?![\w'.])")
            if pattern.subn(b, old[2]) == (new[2], 1):
                return a, b


def destination(t, v, bench, base, wanted, facts):
    st = bench[t]["statement"] + "\n"
    aux = parse(v["aux"], "aux", base, wanted, facts)
    proof = parse(st + v["proof"], "proof", base, wanted, facts, -st.count("\n"))
    return aux | proof


def reviewed_submissions(stage, jobs, finish, selected_at, sel, bench, base, wanted, visible, final):
    rows = []
    for jid, submit in jobs.items():
        receipt = finish[jid]
        run = receipt["native_run_id"]
        require(re.fullmatch("[a-f0-9]{32}", run), "Invalid native run")
        source = (stage / "work/state/refine/runs" / run / "submission.json").read_bytes()
        require(digest(source)==submit["candidate"], "Job fingerprint mismatch")
        payload = json.loads(source)
        require(sorted(payload)==sorted(submit["target_ids"]), "Wrong submission")
        for t, old in payload.items():
            new = sel[t]
            if selected_at[t] == submit:
                require(old==new, "Accepted job differs from cutoff")
                continue
            require(submit["monotonic_ns"] < selected_at[t]["monotonic_ns"], "Late duplicate")
            changed = [k for k in sorted(set(old) | set(new)) if old.get(k)!=new.get(k)]
            libs = {fp(lib):lib["aux"] for lib in old.get("libraries",[])}
            moved_out = bool(old["aux"] and any(old["aux"]==v["aux"] for v in new.get("libraries",[])))
            moved_in = bool(new["aux"] and new["aux"] in libs.values())
            facts = visible(set(old["imports"]) & sel.keys())
            prior = destination(t, old, bench, base, wanted, facts)
            shared = set(prior) & set(final[t])
            edits = []
            for k in sorted(shared):
                for x,y in zip(prior[k].steps, final[t][k].steps):
                    if x[2]!=y[2]:
                        pair = single_change(x,y)
                        if pair:
                            edits.append(" -> ".join(pair))
                        break
            rows.append(dict(target=t, prior_run=run, job_status=receipt["status"],
                             selected_job=selected_at[t]["job_id"], changed_fields=" ".join(changed),
                             aux_to_library=int(moved_out), library_to_aux=int(moved_in),
                             aligned_declarations=len(shared), single_edits=" | ".join(edits)))
    return sorted(rows, key=lambda r:r["target"])


def later_witness(stage, probes, e, old, failed_command, a, b, ends, submit, base):
    """Look for the original command with only that fact edited, and follow the native result."""
    refs = re.compile(r"(?<![\w'.])" + re.escape(a) + r"(?![\w'.])")
    start, stop = failed_command[4:]
    raw = old[start:stop].rstrip()
    updated, count = refs.subn(b, raw)
    require(count == 1, "Ambiguous change within the command")
    through = old[:start] + updated
    edited = through + old[start+len(raw):]
    def elapsed(x, y):
        return round((x["monotonic_ns"] - y["monotonic_ns"]) / 1e9, 3)
    fail = ends[e["probe_id"]]
    first = done = query = first_old = first_b = None
    total = 0
    for p in probes:
        f = ends[p["probe_id"]]
        if f["monotonic_ns"] >= submit["monotonic_ns"] or not f.get("body_started"):
            continue
        text, log = read_probe(stage, p)
        if p["probe_purpose"] in ("proof","helper"):
            total += 1
            if p["probe_id"] == e["probe_id"]:
                rank = total
            if first_b is None and re.search(r"(?<![\w'.])"+re.escape(b)+r"(?![\w'.])", mask_syntax(text)[0]):
                first_b = p
        if p["probe_purpose"]=="query" and f["status"]=="finished" and not first:
            named = re.search(r"(?m)^" + re.escape(base.get(b,b)) + ":", log)
            thm = any(l.strip().startswith("thm ") and b in l.split()[1:] for l in text.splitlines())
            if named or thm:
                info = (p, f, "thm" if thm else "find_theorems", norm(text))
                if f["monotonic_ns"] < e["monotonic_ns"]:
                    first_old = first_old or info
                if p["monotonic_ns"] > fail["monotonic_ns"]:
                    query = query or info
        if p["monotonic_ns"] <= fail["monotonic_ns"] or p["context_hash"] != e["context_hash"]:
            continue
        if p["probe_purpose"] not in ("proof","helper"):
            continue
        if not text.startswith(through) or (text[len(through):] and not text[len(through)].isspace()):
            continue
        error = FAIL.findall(log)
        stopped = int(error[-1][1]) if error else 0
        if not first:
            first = (p, f, text==edited, stopped)
        if not done and f["status"]=="finished":
            done = (p, f, bool(re.search(r"\boops\b", mask_syntax(text)[0])))
    if not first:
        return None
    p, f, exact, stopped = first
    require(first_b, "Successor missing B")
    require(not query or query[1]["monotonic_ns"] < p["monotonic_ns"], "Query does not precede retry")
    return dict(first_B_body=first_b["probe_id"], first_B_is_retry=int(p==first_b),
                failed_rank=rank, actor_probes=total, failed_attempt=e["attempt_id"], retry_attempt=p["attempt_id"],
                 prior_B_query=first_old[0]["probe_id"] if first_old else "",
                intervening_query=query[0]["probe_id"] if query else "",
                query_method=query[2] if query else "", query_text=query[3] if query else "",
                query_elapsed_s=elapsed(query[1],fail) if query else "",
                retry=p["probe_id"], retry_status=f["status"], retry_stopped_line=stopped or "",
                whole_input_one_edit=int(exact), advanced=int(f["status"]=="finished" or stopped>failed_command[1]),
                retry_elapsed_s=elapsed(f,fail), first_finished=done[0]["probe_id"] if done else "",
                finished_elapsed_s=elapsed(done[1],fail) if done else "",
                finished_contains_oops=int(done[2]) if done else "",
                submit_elapsed_s=elapsed(submit,fail), submit_event=submit["event_id"])


def compare(stage, index, out):
    frozen = json.loads((HERE.parent / "reuse-audit/historical_groups.json").read_bytes())
    audit = json.loads((HERE.parent / "query-lifecycle/replay-summary.json").read_bytes())
    timeline = (stage / "log/timeline.jsonl").read_bytes()
    benchmark = (stage / "task/benchmark.json").read_bytes()
    require(digest(timeline) == audit["timeline_sha256"] and digest(benchmark) == frozen["benchmark_sha256"],
            "Wrong archive")
    bench = {v["id"]:v for v in json.loads(benchmark)["contracts"]}
    sel = json.loads((stage / "log/cutoff/selected.json").read_bytes())
    base = base_facts(index, audit)
    src, edges, visible = references(sel, bench)
    wanted = {k.rsplit(".",1)[-1] for k in base} | set().union(*src.values())
    events = sorted(map(json.loads, timeline.splitlines()), key=lambda e:e["monotonic_ns"])
    by = defaultdict(list)
    for e in events:
        by[e["event_type"]].append(e)
    jobs = {e["job_id"]:e for e in by["job_submitted"]}
    finish = {e["job_id"]:e for e in by["job_finished"]}
    selected_at = {}
    for e in by["selection_committed"]:
        require(not e["removed"] and not e["replaced"], "Non-append-only archive")
        for t in e["added"]:
            require(t not in selected_at and fp(sel[t]) == e["versions"][t], "Selected version mismatch")
            selected_at[t] = jobs[e["job_id"]]
    require(sel.keys()==selected_at.keys()==bench.keys(), "Missing acceptance")
    final = {}
    stats = {t:Counter() for t in sel}
    groups = {"all": set(sel), **{k:set(ids) for k,ids in frozen["groups"].items()}}
    for t,v in sel.items():
        facts = visible(edges[t], src[t])
        final[t] = destination(t,v,bench,base,wanted,facts)
        stats[t]["final_units"] = len(final[t])
        stats[t]["final_with_refs"] = sum(bool(u.refs()) for u in final[t].values())
    jobs_csv = reviewed_submissions(stage, jobs, finish, selected_at, sel, bench, base, wanted, visible, final)
    ends = {e["probe_id"]:e for e in by["probe_finished"]}
    activity = defaultdict(list)
    for e in by["probe_queued"]:
        activity[e["thread_id"],e["logical_target"]].append(e)
    rows, changes, pairs = [], [], []
    for e in by["probe_queued"]:
        if e["probe_purpose"] not in ("proof","helper"):
            continue
        t, pid = e["logical_target"], e["probe_id"]
        f, job, s = ends[pid], selected_at[t], stats[t]
        s["probes"] += 1
        s["recorded_closure"] += bool(e["closure"])
        if f["monotonic_ns"] >= job["monotonic_ns"] or not f.get("body_started"):
            continue
        s["checked_body"] += 1
        body, diag = read_probe(stage, e)
        facts = visible(e["closure"]) if e["closure"] else {}
        units = parse(body, "body", base, wanted, facts)
        match = [u for k,u in units.items() if k in final[t]]
        s["matched"] += bool(match)
        err = FAIL.findall(diag) if f["status"] == "error" else []
        where = (err[-1][0], int(err[-1][1])) if err else None
        s["error_at_command"] += bool(where)
        for old in match:
            new = final[t][old.statement]
            prior, accepted = old.bindings(), new.bindings()
            a = changed_names(prior, accepted, new.text)
            b = changed_names(accepted, prior, old.text)
            if a and b:
                rows.append(dict(target=t, declaration=old.name, probe=pid, status=f["status"],
                                 removed=" ".join(sorted(a)), added=" ".join(sorted(b))))
            if not where:
                continue
            possible = [j for j,step in enumerate(old.steps) if step[:2]==where]
            if len(possible)!=1:
                continue
            j, = possible
            if j>=len(new.steps) or any(x[2]!=y[2] for x,y in zip(old.steps[:j],new.steps[:j])):
                continue
            x, y = old.steps[j], new.steps[j]
            s["aligned_error"] += 1
            s["aligned_external"] += bool(x[3])
            s["aligned_generated"] += any(key.startswith("generated/") for key in x[3].values())
            removed = changed_names(x[3], y[3], y[2])
            added = changed_names(y[3], x[3], x[2])
            pair = single_change(x,y)
            if not (pair or (removed and added)):
                continue
            diag_text = diag.split("PROBE_ERROR ")[-1].splitlines()[0]
            row = dict(target=t, declaration=old.name, field=new.field, actor=e["agent_id"],
                       submitter=job["agent_id"], probe=pid, failed_line=x[1], final_line=y[1],
                       diagnostic=diag_text, before=x[2], after=y[2],
                       removed=" ".join(sorted(removed)), added=" ".join(sorted(added)),
                       single_change=int(bool(pair)), name_unresolved=int("Undefined fact" in diag_text))
            changes.append(row)
            if not pair or row["name_unresolved"]:
                continue
            A,B = pair
            trace = later_witness(stage, activity[e["thread_id"],t], e, body, x, A, B, ends, job, base)
            if trace:
                source = (stage / "log/cutoff/repo" / f"Goal_{t}.thy").read_text()
                raw = sel[t][new.field].splitlines()[y[1]-1].strip()
                at = [i for i,l in enumerate(source.splitlines(),1) if raw==l.strip()]
                require(len(at) == 1, "Ambiguous final command")
                pairs.append(dict(**row, repo_line=at[0], A=A, B=B, A_canonical=x[3][A], B_canonical=y[3][B],
                                  A_in_final_unit=int(x[3][A] in new.refs()),
                                  A_in_final_target=int(any(x[3][A] in u.refs() for u in final[t].values())),
                                  statement=old.statement, **trace))
    def summarize(pool):
        def counts(rows):
            rr = [r for r in rows if r["target"] in pool]
            return dict(records=len(rr), targets=len({r["target"] for r in rr}),
                        declarations=len({(r["target"], r["declaration"]) for r in rr}))
        strong = [r for r in pairs if r["advanced"] and r["first_finished"]]
        earlier = [r for r in jobs_csv if r["target"] in pool]
        return dict(targets=len(pool), earlier_submissions=len(earlier),
                    earlier_different=sum(bool(r["changed_fields"]) for r in earlier),
                    formal_single_edits=sum(bool(r["single_edits"]) for r in earlier),
                    records=sum((stats[t] for t in pool),Counter()),
                    targets_with=Counter(k for t in pool for k,v in stats[t].items() if v),
                    declaration_diff=counts(rows), command_diff=counts(changes),
                    declaration_generated_both=counts([r for r in rows if "generated/" in r["added"]
                                                       and "generated/" in r["removed"]]),
                    command_generated_either=counts([r for r in changes if "generated/" in r["added"]
                                                     or "generated/" in r["removed"]]),
                    command_single_change=counts([r for r in changes if r["single_change"]]),
                    same_input_through_command=counts(pairs), advanced_then_finished=counts(strong),
                    immediate_finish=counts([r for r in strong if r["retry_status"]=="finished"]),
                    immediate_finish_whole=counts([r for r in strong if r["whole_input_one_edit"]
                                                   and r["retry_status"]=="finished"]),
                    whole_input_one_change=counts([r for r in strong if r["whole_input_one_edit"]]),
                    query_between=counts([r for r in strong if r["intervening_query"]]),
                    query_then_whole_change=counts([r for r in strong if r["intervening_query"] and r["whole_input_one_edit"]]))
    report = dict(campaign=RUN, timeline_sha256=digest(timeline), benchmark_sha256=digest(benchmark),
                  index_sha256=audit["index_sha256"], groups={k:summarize(g) for k,g in groups.items()})
    out.mkdir(parents=True,exist_ok=True)
    csv_save(out/"history-submissions.csv", jobs_csv)
    csv_save(out/"history-declarations.csv", rows)
    csv_save(out/"history-commands.csv", changes)
    csv_save(out/"history-pairs.csv", pairs)
    (out/"history-summary.json").write_text(json.dumps(report, indent=2, sort_keys=True)+"\n")
    for g, r in report["groups"].items():
        if g in {"all", "both", "high_probe"}:
            print(g,r)
    for r in pairs:
        print(r["target"],r["A"],r["B"],r["whole_input_one_edit"],r["advanced"],r["first_finished"],r["query_method"])


if __name__ == "__main__":
    config = json.loads((HERE.parent / "query-lifecycle/replay-summary.json").read_bytes())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, default=ROOT/"reports"/RUN)
    parser.add_argument("--index", type=Path, default=ROOT/"reports/pm-foundation"/config["environment"]/"base.sqlite")
    parser.add_argument("--out", type=Path, default=HERE)
    args = parser.parse_args()
    compare(args.stage, args.index, args.out)

