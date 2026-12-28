"""Audit selected external helper citations, their first observed draft and alternatives.

Run from the repository root. Inputs are archived; no model or Isabelle is called.
"""
from collections import Counter, defaultdict
from functools import lru_cache
from hashlib import sha256
import csv
import json
import re
import sys

from local_evidence import HERE, AUDIT, ROOT, rows, digest, read_request
sys.path.insert(0, str(AUDIT))
sys.path.insert(0, str(HERE.parents[2]))
import abstraction as ab
from regen.v5.work.usage_examples import _references, _ASSUMPTION, mask_syntax


def write(name, data):
    with (HERE / (name + ".csv")).open("w", newline="") as out:
        w = csv.DictWriter(out, data[0].keys(), lineterminator="\n")
        w.writeheader()
        w.writerows(data)


def read():
    cohort = json.loads((HERE.parent/"reuse-audit/historical_groups.json").read_bytes())
    assert sha256((ROOT/"task/benchmark.json").read_bytes()).hexdigest() == cohort["benchmark_sha256"]
    blob = (ROOT/"work/state/refine/selected.json").read_bytes()
    assert sha256(blob).hexdigest() == json.loads((AUDIT/"validation.json").read_bytes())["selection"]
    selected = json.loads(blob)
    libs = {ab.library_id(x): x for v in selected.values() for x in v.get("libraries", [])}
    attached = {t: {ab.library_id(x) for x in v.get("libraries", [])} for t,v in selected.items()}
    contents = selected | libs
    dep = {p: set(v["imports"]) | attached.get(p, set()) for p,v in contents.items()}

    @lru_cache(None)
    def scope(t):
        return dep[t].union(*(scope(j) for j in dep[t]))

    scopes = {t:scope(t) for t in contents}
    events = []
    with (ROOT / "log/timeline.jsonl").open() as log:
        for e in map(json.loads, log):
            if e["event_type"] in {"job_submitted","selection_committed","probe_queued",
                                   "retrieved","library_read","helper_decision"}:
                events.append(e)
    events.sort(key=lambda e:e["utc_ns"])
    jobs, accepted, submitted = {}, {}, {}
    for e in events:
        if e["event_type"]=="job_submitted":
            jobs[e["job_id"]] = e
        if e["event_type"]=="selection_committed":
            assert not e["removed"] and not e["replaced"]
            for t in e["added"]:
                assert digest(selected[t]) == e["versions"][t] and t not in accepted
                accepted[t] = e["utc_ns"]
                submitted[t] = jobs[e["job_id"]]
                for p in attached[t]:
                    accepted.setdefault(p, e["utc_ns"])
    assert accepted.keys() == contents.keys()
    return cohort, selected, contents, scopes, attached, submitted, accepted, events


def statements(contents):
    st, proof = {}, {}
    for p,v in contents.items():
        for k,n,tokens in ab.declarations(v["aux"]):
            if k in ab.HELPERS:
                i = next(i for i,tok in enumerate(tokens) if tok in ab.PROOF)
                assert (p,n) not in st
                st[p,n], proof[p,n] = tokens[:i],tokens[i:]
    assert len(st)==2897
    return st, proof


def normalize(s):
    return " ".join(s.split())


def simple(st):
    """Conservative screen for same conclusion with a literal subset of assumptions.

    Handles single quoted propositions with leading meta implications, and single
    shows blocks with named assumptions. Skip multi-conclusion and complex forms.
    Preserve names, variable spelling, type syntax and order of fixes.
    """
    if not st or st[0] != ":":
        return
    st = st[1:]
    fixes = ()
    if st and st[0]=="fixes":
        idx = next((i for i,x in enumerate(st) if x in ("assumes","shows")),None)
        if idx is None:
            return
        fixes,st = st[:idx], st[idx:]
    assumptions = []
    if "shows" in st:
        pre, st = st[:st.index("shows")], st[st.index("shows")+1:]
        if pre and pre[0]!="assumes":
            return
        i = 0
        while i<len(pre):
            if pre[i].startswith('"'):
                assumptions.append(normalize(pre[i][1:-1]))
            elif pre[i] in ("assumes","and"):
                pass
            elif i+1<len(pre) and pre[i+1]==":" and ab.WORD.fullmatch(pre[i]):
                i+=1
            else:
                return
            i+=1
    if len(st)!=1 or not st[0].startswith('"'):
        return
    formula = normalize(st[0][1:-1])
    if any(x in formula for x in (r"\<And>","⋀",r"\<lbrakk>","⟦",r"\<rbrakk>","⟧")):
        return
    parts = re.split(r"\\<Longrightarrow>|⟹",formula)
    if any(not p.strip() or any(p.count(x)!=p.count(y) for x,y in ("()","[]","{}")) for p in parts):
        return
    assumptions.extend(p.strip() for p in parts[:-1])
    return (fixes,parts[-1].strip()), frozenset(assumptions)


def alternatives(st, proof, accepted):
    heads, conclusions = defaultdict(list),defaultdict(list)
    simple_heads = {}
    for key,tokens in st.items():
        heads[tuple(normalize(t) for t in tokens)].append(key)
        parsed = simple(tokens)
        if parsed:
            conclusion, assumptions = parsed
            simple_heads[key] = parsed
            conclusions[conclusion].append((key,assumptions))
    pairs = {}
    for matching in heads.values():
        for a in matching:
            for b in matching:
                if a!=b:
                    pairs[a,b] = "same_header"
    for candidates in conclusions.values():
        for a,x in candidates:
            for b,y in candidates:
                if a!=b and y <= x:
                    pairs.setdefault((a,b),"fewer_premises" if y < x else "same_explicit_premises")
    by_key = defaultdict(list)
    for (a,b),kind in sorted(pairs.items()):
        by_key[a].append((b,kind))
    out = []
    for (a,b),kind in sorted(pairs.items()):
        if kind!="fewer_premises" and a>b:
            continue
        out.append(dict(provider=a[0],name=a[1],other=b[0],alternative=b[1],relation=kind,
                        same_proof=int(proof[a]==proof[b]),other_later=int(accepted[b[0]]>accepted[a[0]]),
                        original_statement=normalize(" ".join(st[a])),other_statement=normalize(" ".join(st[b]))))
    write("statement-pairs",out)
    return by_key, set(simple_heads)


DECL = re.compile(r"(?m)^[ \t]*(?:lemma|theorem|corollary|lemmas)\s+([\w']+)")
BLOCK = re.compile(r"(?m)^[ \t]*(?:lemma|theorem|corollary|lemmas|context|end|definition|abbreviation)\b")


CART = re.compile(r"\\<(?:open|close)>|[‹›]")


def method_code(body):
    """Expose method bodies in all, solves and use ... in, keeping positions stable."""
    code, display = mask_syntax(body, keep_cartouches=True)
    if not CART.search(body):
        return code
    start = None
    depth = 0
    for mark in CART.finditer(display):
        if mark[0] in ("‹", r"\<open>"):
            if not depth and re.search(r"\b(?:all|solves|use\b[^\n]*\bin)\s*$",
                                           code[max(0,mark.start()-256):mark.start()]):
                start = mark.start()
            depth += 1
        elif depth:
            depth -= 1
            if not depth and start is not None:
                stop = mark.end()
                inside = CART.sub(lambda m: " "*len(m[0]), display[start:stop])
                code = code[:start] + mask_syntax(inside)[0] + code[stop:]
                start = None
    return code


def manual_prefix(e, parts, selected, specifications):
    """Reproduce work/probe's ordered automatic segments, including shared libraries."""
    auto = []
    seen = set()
    for dep in e["closure"]:
        value = selected[dep]
        for lib in value.get("libraries", []):
            name = ab.library_id(lib)
            if name not in seen:
                auto.append(lib["aux"] + "\n")
                seen.add(name)
        auto.append(value["aux"] + "\n" + specifications[dep] + "\n" + value["proof"] + "\n")
    assert parts[:len(auto)] == auto, e["probe_id"]
    return parts[len(auto):]


def declarations(text):
    """Match only earlier top-level declarations. A locally assumed name is not a lemma."""
    code, display = mask_syntax(text, keep_cartouches=True)
    for m in DECL.finditer(code):
        yield m[1], m.start(), display


def header(display, start):
    for kind, _, tokens in ab.declarations(display[start:]):
        if kind in ab.HELPERS:
            for j, token in enumerate(tokens):
                if token in ab.PROOF:
                    return tuple(map(normalize, tokens[:j]))
        break


def earlier_assumption(parts, manual, body_before, name):
    """A prior context assumption is text evidence only, not a checked binding."""
    for j, text in [*enumerate(manual, len(parts)-len(manual)+1), (0, body_before)]:
        code = mask_syntax(text)[0]
        for block in re.finditer(r"(?ms)^[ \t]*context\b.*?\bbegin\b",code):
            for m in _ASSUMPTION.finditer(block[0]):
                if m[1]==name:
                    return j, text.count("\n",0,block.start()+m.start(1))+1
    return "", ""


def references(body,wanted):
    code = method_code(body)
    cuts = [0] + [m.start() for m in BLOCK.finditer(code) if m.start()] + [len(code)]
    for start,end in zip(cuts,cuts[1:]):
        seg = code[start:end]
        for q,n,i,c in _references(seg,wanted,_ASSUMPTION.findall(seg)):
            yield q,n,i+start,c+start


def analyze():
    cohort, selected, contents, scopes, attached, submitted, accepted, events = read()
    st,proof = statements(contents)
    by_key,parsed = alternatives(st,proof,accepted)
    refs = {(r["target"],r["provider"],r["name"]):r for r in rows("recall-pairs.csv")}
    assert len(refs)==1550
    high,core = [set(cohort["groups"][key]) for key in ("high_probe","both")]
    wanted = defaultdict(dict)
    for t,p,n in refs:
        assert p in scopes[t] and n not in wanted[t] and (p,n) in st
        wanted[t][n] = p
    names = defaultdict(set)
    for p,n in st:
        names[n].add(p)
    specs = {v["id"]:v["statement"] for v in json.loads((ROOT/"task/benchmark.json").read_bytes())["contracts"]}
    for t,p,n in refs:
        assert names[n] & (scopes[t] | {t}) == {p}
    final = defaultdict(list)
    for t,lookup in wanted.items():
        for loc in ("aux","proof"):
            text = selected[t][loc]
            for q,n,i,c in references(text, lookup):
                final[t,lookup[n],n].append((loc,text.count("\n",0,i)+1,text.splitlines()[text.count("\n",0,i)].strip()))
    first, first_declaration, count = {}, {}, Counter()
    witness = {}
    queries, reads = defaultdict(list),defaultdict(list)
    decisions = defaultdict(list)
    for e in events:
        kind,when = e["event_type"],e["utc_ns"]
        if kind not in ("retrieved","library_read","helper_decision","probe_queued"):
            continue
        t = e.get("logical_target") or next(iter(e.get("target_ids",[])),None)
        if t not in wanted or e["thread_id"]!=submitted[t]["thread_id"] or when>=submitted[t]["utc_ns"]:
            continue
        if kind=="retrieved":
            queries[t].append((when,[(h["id"],h["name"]) for h in e["hits"] if h["state"]=="selected"]))
        if kind=="library_read":
            reads[t,e["provider"]].append(when)
        if kind=="helper_decision":
            decisions[t,e["provider"],e.get("name")].append((when,e["choice"]))
        if kind!="probe_queued" or e["probe_purpose"] not in {"proof","helper"}:
            continue
        count["probes"]+=1
        parts,body = read_request(e)
        manual = manual_prefix(e, parts, selected, specs)
        available = set(e["closure"]).union(*(attached[p] for p in e["closure"]))
        assert all(accepted[p]<when for p in available)
        count["auto_prefix_checked"] += bool(e["closure"])
        pending = {n for n,p in wanted[t].items() if (t,p,n) not in first}
        if not pending:
            continue
        body_words = set(ab.WORD.findall(body)) & pending
        local = defaultdict(list)
        for j, part in enumerate(manual, len(parts)-len(manual)+1):
            for n,pos,display in declarations(part):
                if n in pending:
                    local[n].append(("other_prefix", j, pos, display))
        if body_words:
            for n,pos,display in declarations(body):
                if n in pending:
                    local[n].append(("local_body", 0, pos, display))
        # Only declarations preceding this exact site can witness its context.
        for q,n,i,c in references(body,body_words) if body_words else ():
            p = wanted[t][n]
            ident = t,p,n
            if ident in first:
                continue
            current = [m.start() for m in BLOCK.finditer(mask_syntax(body[:c])[0])]
            bound = current[-1] if current else c
            earlier = [d for d in local[n] if d[1] or d[2]<bound]
            in_scope = names[n] & available
            state = ("ambiguous" if len(in_scope)>1 or (in_scope and earlier) or len(earlier)>1 else
                     "in_closure" if p in in_scope else earlier[0][0] if earlier else "not_in_closure")
            statement = ""
            segment = decl_line = ""
            if len(earlier)==1:
                origin, segment, pos, display = earlier[0]
                decl_line = display.count("\n",0,pos)+1
                prior = header(display if segment else display[:bound],pos)
                statement = ("unparsed" if prior is None else "same" if prior==tuple(map(normalize,st[p,n]))
                             else "different")
            assumption = (earlier_assumption(parts, manual, body[:c], n)
                          if state=="not_in_closure" else ("",""))
            witness[ident] = (statement,segment,decl_line,int(p in in_scope),*assumption)
            if earlier:
                first_declaration.setdefault(ident,when)
            first[ident] = (when,e["probe_id"],state,body.count("\n",0,i)+1)
        # Future requests may use these drafts, but never backdate their evidence.
        for n,decls in local.items():
            ident = t,wanted[t][n],n
            if decls and ident not in first:
                first_declaration.setdefault(ident,when)
    out,matched = [],[]
    for (t,p,n),label in sorted(refs.items()):
        key = (t,p,n)
        cut = submitted[t]["utc_ns"]
        seen,probe,state,line = first.get(key,(cut,"","no_probe_site",""))
        stmt,seg,decl_line,closure,ass_seg,ass_line = witness.get(key,("","","","","",""))
        calls = [(dt,hits) for dt,hits in queries[t] if accepted[p]<dt]
        before = [hits for dt,hits in calls if dt<seen]
        assert len(calls)==int(label["calls"]) and int(accepted[p]<cut)==int(label["available"])
        assert any((p,n) in hits for _,hits in calls)==bool(int(label["all"]))
        assert any(accepted[p]<dt for dt in reads[t,p])==bool(int(label["library_read"]))
        locs = final[key]
        assert locs, key
        loc = "|".join(sorted({x[0] for x in locs})) or "unlocated"
        ds = [(dt,choice) for dt,choice in decisions[key] if dt<seen]
        row = dict(target=t,provider=p,name=n,high=int(t in high),core=int(t in core),
                   location=loc,sites=len(locs),direct=int(label["direct"]),available=int(accepted[p]<cut),
                   first_probe=probe,first_line=line,initial_scope=state,
                   pub_before_probe=int(accepted[p]<seen) if probe else "",
                   first_minus_pub_s=round((seen-accepted[p])/1e9,2) if probe else "",
                   local_name_seen=int(key in first_declaration),
                   prior_calls=len(before),prior_name=int(any((p,n) in h for h in before)),
                   prior_provider=int(any(any(j==p for j,_ in h) for h in before)),
                   prior_read=int(any(accepted[p]<dt<seen for dt in reads[t,p])),
                   prior_import=int(any(choice=="import" for _,choice in ds)),
                   before_submit_calls=len(calls),before_submit_name=int(label["all"])>0,
                   same_statement=0,same_visible=0,earlier_visible=0,later_visible=0,strict_visible=0,
                   equal_header=0,strict_declared=0,parsed=int((p,n) in parsed))
        for (other,alt),kind in by_key[p,n]:
            if other==t or t in scopes[other]:
                continue
            if kind=="fewer_premises":
                row["strict_declared"]=1
            else:
                row["equal_header"]=1
            if accepted[other]>=cut or accepted[p]>=cut:
                continue
            visible = other in scopes[t]
            if kind=="fewer_premises":
                row["strict_visible"] |= int(visible)
            else:
                row["same_statement"]=1
                row["same_visible"] |= int(visible)
                row["earlier_visible"] |= int(visible and accepted[other]<accepted[p])
                row["later_visible"] |= int(visible and accepted[other]>accepted[p])
            matched.append(dict(target=t,provider=p,name=n,other=other,alternative=alt,relation=kind,
                                in_final_closure=int(visible),already_cited=int((t,other,alt) in refs),
                                precedes_first=int(accepted[other]<seen) if probe else "",
                                newer=int(accepted[other]>accepted[p]),same_proof=int(proof[p,n]==proof[other,alt]),
                                statement=normalize(" ".join(st[p,n]))))
        if locs:
            row.update(final_field=locs[0][0],final_line=locs[0][1],example=locs[0][2][:380])
        else:
            row.update(final_field="",final_line="",example="")
        row.update(first_declaration_statement=stmt,first_declaration_segment=seg,
                   first_declaration_line=decl_line,first_in_recorded_closure=closure,
                   earlier_context_assumption=int(bool(ass_line)),assumption_segment=ass_seg,assumption_line=ass_line)
        out.append(row)
    write("citation-evidence",out)
    write("citation-alternatives",matched)
    summary = dict(run=ROOT.name,benchmark=cohort["benchmark_sha256"],statements=len(st),
                   parsed=len(parsed),probes=count["probes"],auto_prefix_checked=count["auto_prefix_checked"],groups={})
    for label,members in (("all",set(selected)),("high",high),("core",core)):
        group = [r for r in out if r["target"] in members]
        def stat(records):
            data = dict(combinations=len(records),targets=len({x["target"] for x in records}),
                        sites=sum(x["sites"] for x in records))
            for key in ("available","equal_header","strict_declared","same_statement","same_visible","earlier_visible",
                        "later_visible","strict_visible","prior_name","prior_read","prior_provider","prior_import",
                        "before_submit_name","local_name_seen","parsed","earlier_context_assumption"):
                data[key]=sum(r[key] for r in records)
            for key in ("prior_calls","before_submit_calls"):
                data[key]=sum(r[key]>0 for r in records)
            data["locations"]=dict(Counter(r["location"] for r in records))
            data["scope"]=dict(Counter(r["initial_scope"] for r in records))
            data["declaration_statement"] = dict(Counter(r["first_declaration_statement"] for r in records
                                                       if r["first_declaration_statement"]))
            return data
        data=stat(group)
        data["observed"]=stat([r for r in group if r["first_probe"]])
        data["ready_before_probe"]=stat([r for r in group if r["pub_before_probe"]==1])
        data["not_ready_before_probe"]=stat([r for r in group if r["pub_before_probe"]==0])
        summary["groups"][label]=data
        print(label,json.dumps({k:v for k,v in data.items() if k not in ("observed","ready_before_probe","not_ready_before_probe")}))
        print("early",json.dumps(data["ready_before_probe"]))
    (HERE/"citations.json").write_text(json.dumps(summary,indent=2)+"\n")


if __name__=="__main__":
    analyze()
