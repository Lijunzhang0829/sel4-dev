"""Offline comparison of archived context assumptions with their final provider text.

Run python3 -B docs/pm-v5/substitution/assumptions.py after citations.py.
"""
from collections import Counter, defaultdict
import csv
from hashlib import sha256
import json
import re
import citations as c

ALL = r"\<And>"
IMP = r"\<Longrightarrow>"
OPEN = r"\<lbrakk>"
CLOSE = r"\<rbrakk>"
ATOM = re.compile(r"\\<[^>]+>|[\w']+|[^\w\s(){}\[\];,.'\\]+|[^\s]")
QUOTED = re.compile(r'\s*"((?:\\.|[^"\\])*)"')


def quoted(tokens):
    return [s[1:-1] for s in tokens if s.startswith('"')]


def assumption(r, body):
    span = "\n".join(body.splitlines()[int(r["assumption_line"])-1:int(r["first_line"])])
    label = re.search(r"(?<![\w'])"+re.escape(r["name"])+r'\s*:', span)
    start = label.end()
    values = []
    while m := QUOTED.match(span,start):
        values.append(m[1])
        start = m.end()
    assert values and span[start:].lstrip().split()[0] in ("begin","and","assumes")
    return values


def source(st, values):
    """Preserve order, repetitions and explicit fixes, including multi-conclusion lemmas."""
    fields = st[1:]
    fixes = ()
    if fields[0]=="fixes":
        idx = fields.index("assumes")
        fixes, fields = fields[:idx], fields[idx:]
    if "obtains" in fields:
        if "|" in fields:
            return [], fixes
        pre = ["("+x+")" for x in quoted(fields[:fields.index("obtains")])]
        variables = fields[fields.index("obtains")+1:fields.index("where")]
        facts = quoted(fields[fields.index("where")+1:])
        thesis = values[0].rsplit(IMP,1)[-1].strip()
        if not re.fullmatch(r"\w+",thesis) or thesis in ATOM.findall(" ".join(fields)):
            thesis = "thesis"
        clause = "(" + ALL + " ".join(variables) + ". " + IMP.join([*facts, thesis]) + ")"
        return [IMP.join([*pre, clause, thesis])], fixes
    pre = []
    if "shows" in fields:
        pre, fields = ["("+x+")" for x in quoted(fields[:fields.index("shows")])], fields[fields.index("shows")+1:]
    return [IMP.join([*pre, "("+goal+")" if pre and goal.startswith(ALL) else goal])
            for goal in quoted(fields)], fixes


def split(tokens, delimiter):
    depth = 0
    out = [[]]
    for token in tokens:
        if token in ("(","[","{",OPEN):
            depth += 1
        elif token in (")","]","}",CLOSE):
            depth -= 1
        if not depth and token==delimiter:
            out.append([])
        else:
            out[-1].append(token)
    assert depth==0,tokens
    return out


def trim(tokens):
    while tokens and tokens[0]=="(" and tokens[-1]==")":
        depth = 0
        for i,t in enumerate(tokens):
            depth += (t=="(") - (t==")")
            if depth==0:
                break
        if i<len(tokens)-1:
            break
        tokens=tokens[1:-1]
    return tuple(tokens)


def shape(prop):
    ts = ATOM.findall(prop)
    binders = []
    if ts[0]==ALL:
        depth = 0
        for end, value in enumerate(ts):
            depth += (value=="(") - (value==")")
            if value=="." and not depth:
                break
        binders,ts = ts[1:end],ts[end+1:]
    parts = []
    for item in split(ts,IMP):
        if item[0]==OPEN and item[-1]==CLOSE:
            parts.extend(trim(part) for part in split(item[1:-1],";"))
        else:
            parts.append(trim(item))
    return binders,parts


def compare(values, st):
    forms, fixes = source(st,values)
    a,b = [shape(x) for x in values], [shape(x) for x in forms]
    same = [p for _,p in a]==[p for _,p in b]
    if same:
        if fixes or any("::" in variables for variables,_ in a):
            return "same_body_with_types"
        return "obtains" if "obtains" in st else "same_body"
    if len(a)==len(b)==1 and len(a[0][1])==len(b[0][1]):
        # Allow a bijection between differently spelled outer variables.
        # Require every differing actual spelling to be explicitly bound.
        mapping = {}
        for observed,expected in zip(a[0][1],b[0][1]):
            if len(observed)!=len(expected):
                return "changed"
            for x,y in zip(observed,expected):
                if x!=y and not (x in a[0][0] and re.fullmatch(r"[a-zA-Z][\w']*",y)):
                    return "changed"
                if mapping.setdefault(x,y)!=y:
                    return "changed"
        if len(set(mapping.values()))==len(mapping):
            return "variable_spelling"
    return "changed"



def version(p,contents):
    if p.startswith("Library_"):
        return p[8:]
    return sha256((json.dumps(contents[p],sort_keys=True,ensure_ascii=False)+"\n").encode()).hexdigest()


def evidence(row,e,prior,p,n,expected,accepted):
    # Inspect events of the submitting thread, on this target, strictly before this request.
    current = e["attempt_id"]
    found = defaultdict(list)
    for z in prior:
        if z["utc_ns"]>=e["utc_ns"]:
            continue
        kind = z["event_type"]
        if kind=="retrieved":
            for h in z["hits"]:
                if (h["id"],h["name"])!=(p,n):
                    continue
                if h["state"]=="selected":
                    assert h["version"]==expected and accepted<z["utc_ns"]
                    found["named"].append(z)
                if h["state"]=="draft":
                    found["draft_hit"].append(z)
        elif kind=="library_read" and z["provider"]==p:
            assert z["version"]==expected and accepted<z["utc_ns"]
            found["read"].append(z)
        elif kind=="helper_decision" and z["provider"]==p and z.get("name")==n and z["choice"]=="import":
            found["decision"].append(z)
    for channel in ("named","read","draft_hit","decision"):
        same = [z for z in found[channel] if current and z["attempt_id"]==current]
        row[channel+"_event"] = found[channel][0]["event_id"] if found[channel] else ""
        row[channel+"_same_attempt"] = same[0]["event_id"] if same else ""
    row["seen_prior"] = int(bool(found["named"] or found["read"]))
    row["seen_same_attempt"] = int(bool(row["named_same_attempt"] or row["read_same_attempt"]))


def summary(data):
    return dict(labels=len(data),targets=len({r["target"] for r in data}),
                providers=len({(r["provider"],r["name"]) for r in data}),
                probes=len({r["probe"] for r in data}),match=Counter(r["match"] for r in data),
                stage=Counter(r["stage"] for r in data),
                by_stage={stage:Counter(r["match"] for r in data if r["stage"]==stage)
                          for stage in sorted({r["stage"] for r in data})},
                prior={k:sum(bool(r[k]) for r in data) for k in
                       ["named_event","read_event","draft_hit_event","decision_event","seen_prior","seen_same_attempt",
                        "named_same_attempt","read_same_attempt","decision_same_attempt"]},
                first_result=Counter(r["first_result"] for r in data),
                distinct_results=Counter({r["probe"]:r["first_result"] for r in data}.values()),
                position=Counter(r["position"] for r in data),
                same_attempt_ids=len({r["probe"] for r in data if r["seen_same_attempt"]}),
                any_text=Counter(r["match"] for r in data if r["seen_prior"]))


def main():
    _,selected,contents,scopes,attached,sub,acc,events = c.read()
    stmts,_ = c.statements(contents)
    with (c.HERE/"citation-evidence.csv").open() as f:
        labels = [r for r in csv.DictReader(f) if r["earlier_context_assumption"]=="1"]
    assert len(labels)==332
    probes = {e["probe_id"]:e for e in events if e["event_type"]=="probe_queued"}
    prior = defaultdict(list)
    for z in events:
        if z["event_type"] in {"retrieved","library_read","helper_decision"}:
            for t in z["target_ids"]:
                prior[t,z["thread_id"]].append(z)
    end = {z["probe_id"]:z for z in map(json.loads,(c.ROOT/"log/timeline.jsonl").read_text().splitlines())
           if z["event_type"]=="probe_finished"}
    output = []
    for r in labels:
        t,p,n = r["target"],r["provider"],r["name"]
        e = probes[r["first_probe"]]
        assert r["assumption_segment"]=="0"
        body = c.read_request(e)[1]
        values = assumption(r,body)
        st = stmts[p,n]
        match = compare(values,st)
        row = dict(target=t, provider=p, name=n, match=match, high=r["high"], core=r["core"],
                   assumption=" | ".join(map(c.normalize,values)), statement=c.normalize(" ".join(st)))
        result = end[e["probe_id"]]
        stage = ("published" if acc[p]<e["utc_ns"] else
                 "published_by_submit" if acc[p]<sub[t]["utc_ns"] else "not_published_by_submit")
        log = (c.ROOT/"work"/e["diagnostic"]).read_text()
        where = re.findall(r'^At command "([^"]+)" \(line (\d+) of "input"\)$',log,re.M)
        cmd = where[-1][0] if where and result["body_started"] else ""
        line = int(where[-1][1]) if cmd else 0
        position = ("finished" if result["status"]=="finished" else
                    "not_started" if not result["body_started"] else
                    "unknown" if not line else
                    "later_line" if line>int(r["first_line"]) else
                    "same_line" if line==int(r["first_line"]) else "earlier_line")
        row.update(stage=stage,actor=e["agent_id"],attempt=e["attempt_id"],
                   error_command=cmd,error_line=line or "",position=position,
                   probe=e["probe_id"], assumption_line=int(r["assumption_line"]), use_line=int(r["first_line"]),
                   first_result=result["status"], seconds_after_publication=r["first_minus_pub_s"],
                   final_field=r["final_field"],final_line=r["final_line"],obtains=int("obtains" in st))
        evidence(row,e,prior[t,e["thread_id"]],p,n,version(p,contents),acc[p])
        assert bool(row["read_event"])==bool(int(r["prior_read"]))
        assert bool(row["named_event"])==bool(int(r["prior_name"]))
        output.append(row)
    c.write("assumptions",output)
    groups = {group:summary([r for r in output if group=="all" or r[group]=="1"])
              for group in ("all","high","core")}
    result = dict(run=c.ROOT.name, groups=groups,
                  timeline_sha256=sha256((c.ROOT/"log/timeline.jsonl").read_bytes()).hexdigest(),
                  citation_evidence_sha256=sha256((c.HERE/"citation-evidence.csv").read_bytes()).hexdigest())
    (c.HERE/"assumptions.json").write_text(json.dumps(result,indent=2,sort_keys=True)+"\n")
    print(json.dumps(groups,indent=2))
    print([(r["target"],r["name"]) for r in output if r["match"]=="changed"])


if __name__=="__main__":
    main()

