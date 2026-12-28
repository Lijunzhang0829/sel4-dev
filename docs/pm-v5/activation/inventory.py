"""Forward-only context-assumption inventory for the Refine reuse-001 archive.

Run python3 -B docs/pm-v5/activation/inventory.py from the repository root.
Only score() uses accepted final syntax or earlier retrospective labels.
"""
from collections import Counter, defaultdict
import csv
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "substitution"))
import assumptions as prior
import citations as ci
from exposure import outputs
from local_drafts import HEAD, PROOF

ROOT = ci.ROOT
MS = 1_000_000
CONTEXT = re.compile(r"(?ms)^[ \t]*context\b(?P<args>.*?)(?P<stop>\bbegin\b|"
                     r"^[ \t]*(?:context|lemma|theorem|corollary|definition)\b|\Z)")
BIND = re.compile(r"\b(?:assumes|and)\s+([^\s:\[]+)\s*(?:\[[^\]]*\]\s*)?:(?!:)")
NAME = re.compile(r"\b(?:lemma|theorem|corollary)\s+([\w']+)")
VALID = re.compile(r"[A-Za-z][\w']*")
BOUNDARY = re.compile(r"(?m)^[ \t]*(context|end)\b")


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(text):
    return sha256(text.encode()).hexdigest()


def save(name, values):
    with (HERE / name).open("w", newline="") as f:
        writer = csv.DictWriter(f, list(values[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(values)


def bindings(text):
    """Read all names following an assumes clause, even in unfinished context headers."""
    if not ("context" in text and "assumes" in text):
        return []
    code, display = ci.mask_syntax(text, keep_cartouches=True)
    result = []
    for context in CONTEXT.finditer(code):
        keyword = re.search(r"\bassumes\b", context["args"])
        if keyword is None:
            continue
        start = context.start("args") + keyword.start()
        stop = context.end("args")
        names = list(BIND.finditer(code, start, stop))
        check(names, "Unrecognized context assumes")
        for i, mark in enumerate(names):
            end = names[i+1].start() if i+1<len(names) else stop
            pos = mark.end()
            values = []
            while q := prior.QUOTED.match(display, pos, end):
                values.append(ci.normalize(q[1]))
                pos = q.end()
            malformed = not (context["stop"]=="begin" and values and VALID.fullmatch(mark[1])
                             and not display[pos:end].strip())
            fragment = values if not malformed else [ci.normalize(display[mark.end():end])]
            result.append(dict(name=mark[1], line=text.count("\n",0,mark.start(1))+1,
                               formula=digest(json.dumps(fragment,ensure_ascii=False)),
                               values=tuple(values), malformed=int(malformed),
                               context_fixes=int(bool(re.search(r"\bfixes\b",context["args"]))),
                               start=context.end()))
    return result


def later_references(text, entries):
    """A text-use flag, never a precondition for accepting a binding candidate."""
    if not entries:
        return
    wanted = {a["name"] for a in entries}
    seen = defaultdict(list)
    for q,n,pos,_ in ci.references(text, wanted):
        if not q:
            seen[n].append(pos)
    tokens = list(BOUNDARY.finditer(ci.mask_syntax(text)[0]))
    for a in entries:
        depth, stop = 1, len(text)
        for token in tokens:
            if token.start()<a["start"]:
                continue
            depth += 1 if token[1]=="context" else -1
            if not depth:
                stop = token.start()
                break
        a["referenced"] = int(any(a["start"]<=i<stop for i in seen[a["name"]]))


def source_units(value, contract=None):
    """Auxiliary declarations and published main contracts, each kept with its proof."""
    code, display = ci.mask_syntax(value["aux"], keep_cartouches=True)
    cuts = list(HEAD.finditer(code))
    for j, mark in enumerate(cuts):
        if not mark[1]:
            continue
        stop = cuts[j+1].start() if j+1<len(cuts) else len(code)
        proof = PROOF.search(code, mark.end(), stop)
        check(proof is not None, "Unparsed accepted auxiliary proof")
        head = display[mark.start():proof.start()]
        yield mark[1], "aux", head, display[mark.start():stop]
    if contract:
        yield contract["name"], "main", contract["statement"], contract["statement"]+"\n"+value["proof"]


class Archive:
    """Keep only append-only versions observed through selection_committed."""
    def __init__(self, spec):
        self.spec = spec
        self.entries = {}
        self.candidates = defaultdict(dict)
        self.versions = {}
        self.dependencies = {}
        self.published = {}
        self.drafts = defaultdict(set)
        self.aliases = defaultdict(set)

    def insert(self, provider, value, when, contract=None):
        if provider in self.entries:
            check(value==self.entries[provider] and contract is None, "Non-append-only source")
            return
        self.entries[provider] = value
        self.published[provider] = when
        self.versions[provider] = prior.version(provider,self.entries)
        self.dependencies[provider] = set(value["imports"]) | {
            ci.ab.library_id(v) for v in value.get("libraries",[])}
        for name in re.findall(r"(?m)^[ \t]*lemmas\s+([\w']+)",ci.mask_syntax(value["aux"])[0]):
            self.aliases[name].add(provider)
        for name, kind, text, proof in source_units(value, contract):
            matched = NAME.search(text)
            check(matched and matched[1]==name, (provider,name))
            statement = tuple(ci.ab.TOKENS.findall(text[matched.end():]))
            check(provider not in self.candidates[name], "Duplicate name in one source")
            self.candidates[name][provider] = (statement,kind,ci.normalize(text),ci.normalize(proof))

    def publish(self,e):
        check(not e["removed"] and not e["replaced"], "Non-append-only publication")
        run = e["native_run_id"]
        check(re.fullmatch("[a-f0-9]{32}",run), "Unexpected run path")
        inputs = json.loads((ROOT / "work/state/refine/runs" / run / "manifest.json").read_bytes())["inputs"]
        for t in e["added"]:
            v = inputs[t]
            check(ci.digest(v)==e["versions"][t], "Version mismatch")
            for lib in v.get("libraries",[]):
                self.insert(ci.ab.library_id(lib),lib,e["utc_ns"])
            self.insert(t,v,e["utc_ns"],self.spec[t])
        for t in e["added"]:
            check(e["direct_dependencies"][t]=={p:self.versions[p] for p in self.dependencies[t]},
                  "Receipt dependency mismatch")

    def share(self,e):
        p, = e["target_ids"]
        version = e["version"]
        check(re.fullmatch("[a-f0-9]{64}",version),"Draft path")
        raw = (ROOT/"work/state/refine/drafts"/(version+".json")).read_bytes()
        check(digest(json.loads(raw))==version, "Draft version mismatch")
        self.drafts[p] = set(ci.DECL.findall(ci.mask_syntax(json.loads(raw))[0])) | {self.spec[p]["name"]}

    @lru_cache(None)
    def closure(self,provider):
        return self.dependencies[provider].union(*(self.closure(p) for p in self.dependencies[provider]))


class Screens:
    """Only visible exec/wait results. Keep no transcripts in the output.

    Index raw tool output by literal name, for access only up to the historical cutoff.
    A complete header has to be unique among versions *already* published.
    """
    def __init__(self, threads):
        self.text = defaultdict(list)
        self.compactions = defaultdict(list)
        self.total = 0
        for tid,stamp,call,body,_ in outputs(threads,self.compactions):
            self.total += 1
            text = ci.normalize(body)
            for n in set(NAME.findall(text)):
                self.text[tid,n].append((stamp,call,text))
        for records in self.text.values():
            records.sort(key=lambda r:r[0])

    def evidence(self, tid, name, head, proof, when, cutoff):
        last, complete, earliest = None, False, None
        pattern = re.compile(r"(?<![\w'])"+re.escape(head)+r"(?=\s|$)")
        for ts,call,text in self.text[tid,name]:
            if ts+MS>=cutoff:
                break
            if ts<=when+MS or not pattern.search(text):
                continue
            earliest = earliest or ts
            last = (ts,call)
            complete |= proof in text
        if not last:
            return "",0,"","",0
        return (last[1],int(complete),round((cutoff-last[0])/1e9,3),round((cutoff-earliest)/1e9,3),
                sum(last[0]<ts<cutoff for ts in self.compactions[tid]))


@lru_cache(None)
def compare(values, statement):
    if not statement or statement[0]!=":":
        return "unsupported"
    try:
        return prior.compare(values,statement)
    except (ValueError,IndexError,AssertionError):
        return "unsupported"


def decide(archive, screens, e, a):
    t,thread,when = e["logical_target"], e["thread_id"], e["utc_ns"]
    n = a["name"]
    pool = archive.candidates.get(n,{})
    external = {p:v for p,v in pool.items() if p!=t and t not in archive.closure(p)}
    candidates = []
    for p,(st,kind,head,proof) in sorted(external.items()):
        status = compare(a["values"],st) if not a["malformed"] else "malformed"
        screen = screens.evidence(thread,n,head,proof,archive.published[p],when)
        unique = sum(x[2]==head for x in pool.values())==1
        candidates.append((p,kind,status,head,screen if unique else ("",0,"","",0)))
    match = [x for x in candidates if x[2]=="same_body"]
    one = candidates[0] if len(candidates)==1 else None
    p,kind,status,head,screen = one or ("","","ambiguous" if candidates else "absent","",("",0,"","",0))
    drafts = sorted(k for k,v in archive.drafts.items() if k not in archive.entries and n in v)
    attr_match = ""
    if p and status=="unsupported":
        raw = external[p][0]
        if raw and raw[0]=="[" and "]" in raw:
            attr_match = compare(a["values"],raw[raw.index("]")+1:])
    return dict(provider=p,kind=kind,version=archive.versions.get(p,""),
                prior_aliases=" ".join(sorted(archive.aliases.get(n,()))),
                attribute_stripped_match=attr_match,
                provider_header=digest(head) if head else "", published_candidates=len(pool),
                external_candidates=len(external), blocked_candidates=len(pool)-len(external),
                eligible_providers=" ".join(sorted(external)), draft_providers=" ".join(drafts),
                match=status, strict_candidates=len(match), same_body=int(status=="same_body"),
                display=int(bool(screen[0])),display_call=screen[0],full_proof=screen[1],
                last_display_s=screen[2],first_display_s=screen[3],compactions=screen[4],
                publish_age_s=round((when-archive.published[p])/1e9,3) if p else "",
                recorded_closure=int(bool(p) and (p in e["closure"] or
                     any(p in archive.dependencies[q] for q in e["closure"]))))


def replay(events,spec,screens):
    archive = Archive(spec)
    first, counts, occurrence, windows = {},Counter(),Counter(),[]
    versions = defaultdict(set)
    usage = defaultdict(list)
    statements = {x:v["statement"] for x,v in spec.items()}
    for e in events:
        k = e["event_type"]
        if k=="selection_committed":
            archive.publish(e)
        elif k=="board_share":
            archive.share(e)
        elif k=="probe_queued" and e["probe_purpose"] in ("proof","helper"):
            t = e["logical_target"]
            counts["probes"]+=1
            parts,body = ci.read_request(e)
            extra = ci.manual_prefix(e,parts,archive.entries,statements)
            counts["auto_prefix_verified"] += bool(e["closure"])
            counts["auto_assumption_segments"] += sum("assumes" in p and bool(bindings(p))
                for p in parts[:len(parts)-len(extra)] if "context" in p)
            batch = []
            for idx,text in [*enumerate(extra,len(parts)-len(extra)+1),(0,body)]:
                entries = bindings(text)
                later_references(text, entries)
                for a in entries:
                    key = (e["thread_id"],t,a["name"],a["formula"])
                    versions[key[:3]].add(key[-1])
                    counts["occurrences"] += 1
                    counts["manual_prefix" if idx else "body"] += 1
                    decision = decide(archive,screens,e,a)
                    batch.append(decision)
                    occurrence["available"] += bool(decision["external_candidates"])
                    occurrence["unique"] += decision["external_candidates"]==1
                    occurrence["ambiguous"] += decision["external_candidates"]>1
                    occurrence["same_body"] += decision["same_body"]
                    occurrence["display_same_body"] += decision["same_body"] and decision["display"]
                    if key not in first:
                        first[key] = dict(target=t,actor=e["agent_id"],name=a["name"],formula=a["formula"],
                             thread=e["thread_id"],attempt=e["attempt_id"],probe=e["probe_id"],
                             purpose=e["probe_purpose"],segment=idx,line=a["line"],malformed=a["malformed"],
                             context_fixes=a["context_fixes"],seen_formulas=len(versions[key[:3]]),
                             referenced=a["referenced"],**decision)
                    usage[key].append((e["probe_id"],a["line"],decision["match"],
                                       decision["same_body"],decision["display"],a["referenced"]))
            counts["with_assumptions"] += bool(batch)
            windows.append(dict(probe=e["probe_id"],target=t,actor=e["agent_id"],labels=len(batch),
                unique=sum(r["external_candidates"]==1 for r in batch),
                same_body=sum(r["same_body"] for r in batch),
                display_same_body=sum(r["same_body"]*r["display"] for r in batch)))
    return archive,first,usage,windows,dict(counts),dict(occurrence)

def score(archive, first, usage, events):
    """Join diagnostics, final providers, explicit citations, and legacy labels after replay."""
    ends = {e["probe_id"]:e for e in events if e["event_type"]=="probe_finished"}
    queued = {e["probe_id"]:e for e in events if e["event_type"]=="probe_queued"}
    with (ci.HERE/"assumptions.csv").open() as f:
        legacy = {(r["probe"],int(r["assumption_line"]),r["name"]):r for r in csv.DictReader(f)}
    matched = set()
    frozen = json.loads((ci.HERE.parent/"reuse-audit/historical_groups.json").read_bytes())
    check(frozen["benchmark_sha256"]==sha256((ROOT/"task/benchmark.json").read_bytes()).hexdigest(),"Cohort mismatch")
    groups = frozen["groups"]
    selected = json.loads((ROOT/"log/cutoff/selected.json").read_bytes())
    check(all(selected[t]==archive.entries[t] for t in selected),"Final selection changed")
    cited = defaultdict(set)
    for t,v in selected.items():
        scope = archive.closure(t)
        for field in ("proof","aux"):
            for q,n,i,_ in ci.references(v[field],archive.candidates):
                owners = set(archive.candidates[n]) & scope
                if len(owners)==1 and t not in archive.candidates[n]:
                    cited[t,n].update(owners)
    diagnostics = {}
    for key,r in first.items():
        _,t,n,_ = key
        traces = usage[key]
        source = r["provider"]
        old = {(pid,line,n) for pid,line,*_ in traces} & legacy.keys()
        matched.update(old)
        final = archive.candidates.get(n,{})
        admissible = {p for p in final if p!=t and t not in archive.closure(p)}
        scoped = admissible & archive.closure(t)
        final_source = next(iter(scoped)) if len(scoped)==1 else (
            next(iter(admissible)) if len(admissible)==1 else "")
        if old:
            check(final_source in cited[t,n] and all(legacy[k]["provider"]==final_source for k in old),
                  ("Legacy provider mismatch",t,n))
        retrospective = ("published" if source else "no_source" if not final else
                         "self" if t in final else "cycle" if not admissible else
                         "later" if len(admissible)==1 else "multi")
        if source:
            check(source in admissible,"Non-monotonic admissibility")
        pid = r["probe"]
        f = ends[pid]
        e = queued[pid]
        if pid not in diagnostics:
            data = (ROOT/"work"/e["diagnostic"]).read_text()
            stop = re.findall(r'^At command "([^"]+)" \(line (\d+) of "input"\)$',data,re.M)
            diagnostics[pid] = stop[-1] if stop and f.get("body_started") else ("","")
        command,line = diagnostics[pid]
        first_bound = next((probe for probe,_,_,same,_,_ in traces if same),"")
        r.update(high=int(t in groups["high_probe"]),core=int(t in groups["both"]),
                 n_observed=len(traces),n_probes=len(set(e[0] for e in traces)),
                 any_reference=int(any(e[5] for e in traces)),
                 first_finished=int(f["status"]=="finished"),first_status=f["status"],
                 first_error_command=command,first_error_line=line,
                 any_finished=int(any(ends[u[0]]["status"]=="finished" for u in traces)),
                 matched_probe=first_bound,
                 eventual_match=int(bool(first_bound)),
                 eventual_display_match=int(any(u[3] and u[4] for u in traces)),
                 match_delay_s=round((queued[first_bound]["utc_ns"]-e["utc_ns"])/1e9,3) if first_bound else "",
                 legacy_332=len(old),legacy_at_first=sum(v[0]==pid for v in old),
                 final_source_class=retrospective,final_provider=final_source,
                 final_candidates=len(admissible),final_headers=len(set(v[2] for v in final.values())),
                 final_aliases=" ".join(sorted(archive.aliases.get(n,()))),
                 provider_final_scope=int(bool(final_source) and final_source in archive.closure(t)),
                 final_citation=int(bool(final_source) and final_source in cited[t,n]),
                 final_role=final[final_source][1] if final_source else "")
    check(len(legacy)==332 and matched==legacy.keys(),("Missing legacy bindings",len(legacy)-len(matched)))
    return list(first.values())


def summarize(rows):
    first_names = {}
    by_name = defaultdict(list)
    for r in rows:
        k = r["target"],r["thread"],r["name"]
        first_names.setdefault(k,r)
        by_name[k].append(r)
    def count(predicate):
        return sum(bool(predicate(r)) for r in rows)
    return dict(versions=len(rows), targets=len({r["target"] for r in rows}),
                probes=len({r["probe"] for r in rows}),names=len(first_names),
                occurrences=sum(r["n_observed"] for r in rows),
                unique_spellings=len({r["name"] for r in rows}),
                repeated_name_versions=sum(len(a)>1 for a in by_name.values()),
                first_name_match=sum(r["same_body"] for r in first_names.values()),
                first_name_display_match=sum(r["same_body"]*r["display"] for r in first_names.values()),
                formula_changed_after_match=sum(any(x["same_body"] for x in a[:-1]) and
                                               not a[-1]["same_body"] for a in by_name.values()),
                malformed=count(lambda r:r["malformed"]),
                implicit_context_fixes=count(lambda r:r["context_fixes"]),
                active_publications=count(lambda r:r["published_candidates"]),
                excluded_source=count(lambda r:r["blocked_candidates"]),
                multiple_published=count(lambda r:r["published_candidates"]>1),
                multiple_by_cutoff=count(lambda r:r["final_candidates"]>1),
                different_headers_by_cutoff=count(lambda r:r["final_headers"]>1),
                prior_aliases=count(lambda r:r["prior_aliases"]),
                alias_only_by_cutoff=count(lambda r:r["final_source_class"]=="no_source" and r["final_aliases"]),
                attribute_stripped=Counter(r["attribute_stripped_match"] for r in rows if r["attribute_stripped_match"]),
                multiple_eligible=count(lambda r:r["external_candidates"]>1),
                draft_same_name=count(lambda r:r["draft_providers"]),
                unique=count(lambda r:r["provider"]),
                roles=Counter(r["kind"] for r in rows if r["provider"]),
                matches=Counter(r["match"] for r in rows),
                display=count(lambda r:r["display"]),
                display_by_match=Counter(r["match"] for r in rows if r["display"]),
                same_body=count(lambda r:r["same_body"]),
                same_body_without_fixes=count(lambda r:r["same_body"] and not r["context_fixes"]),
                displayed_same_body=count(lambda r:r["same_body"] and r["display"]),
                full_proof_same_body=count(lambda r:r["same_body"] and r["full_proof"]),
                display_without_fixes=count(lambda r:r["same_body"] and r["display"] and not r["context_fixes"]),
                match_targets=len({r["target"] for r in rows if r["same_body"]}),
                display_match_targets=len({r["target"] for r in rows if r["same_body"] and r["display"]}),
                compacted_same_body=count(lambda r:r["same_body"] and r["compactions"]),
                kinds_same_body=Counter(r["kind"] for r in rows if r["same_body"]),
                closure_same_body=count(lambda r:r["same_body"] and r["recorded_closure"]),
                eventual_match=count(lambda r:r["eventual_match"]),
                eventual_display_match=count(lambda r:r["eventual_display_match"]),
                referenced=count(lambda r:r["referenced"]),
                any_reference=count(lambda r:r["any_reference"]),
                first_status=Counter(r["first_status"] for r in rows),
                first_finished=count(lambda r:r["first_finished"]),
                any_finished=count(lambda r:r["any_finished"]),
                final_citation=count(lambda r:r["final_citation"]),
                matched_final_citation=count(lambda r:r["final_citation"] and r["same_body"]),
                final_source_class=Counter(r["final_source_class"] for r in rows),
                legacy_332=sum(r["legacy_332"] for r in rows),
                legacy_at_first=sum(r["legacy_at_first"] for r in rows))


def by_request(windows,cohort):
    """Include repeat probes. Empty inventories never qualify for full coverage."""
    requests = [r for r in windows if r["target"] in cohort]
    active = [r for r in requests if r["labels"]]
    stats = dict(probes=len(requests), nonempty=len(active))
    for k in ("unique","same_body","display_same_body"):
        full = [r for r in active if r[k]==r["labels"]]
        stats[k] = dict(any=sum(bool(r[k]) for r in active), all=len(full),
                        all_targets=len({r["target"] for r in full}))
    return stats


def main():
    specs = {v["id"]:v for v in json.loads((ROOT/"task/benchmark.json").read_bytes())["contracts"]}
    timeline = (ROOT/"log/timeline.jsonl").read_bytes()
    events = sorted(map(json.loads,timeline.splitlines()),key=lambda e:e["utc_ns"])
    check(all(x["utc_ns"]<y["utc_ns"] and x["monotonic_ns"]<y["monotonic_ns"]
              for x,y in zip(events,events[1:])),"Timeline order is ambiguous")
    threads = {e["thread_id"] for e in events if e["event_type"]=="probe_queued" and e["probe_purpose"] in ("proof","helper")}
    screens = Screens(threads)
    archive,first,usage,windows,counts,occurrence = replay(events,specs,screens)
    labels = score(archive,first,usage,events)
    selection = {
        "all":labels, "high":[r for r in labels if r["high"]], "core":[r for r in labels if r["core"]],
        "legacy":[r for r in labels if r["legacy_332"]], "outside_legacy":[r for r in labels if not r["legacy_332"]],
        "first_used":[r for r in labels if r["referenced"]], "ever_used":[r for r in labels if r["any_reference"]],
        "never_finished":[r for r in labels if not r["any_finished"]],
        "first_finished":[r for r in labels if r["first_finished"]],
        "first_error":[r for r in labels if r["first_status"]=="error"],
        "once_only":[r for r in labels if r["n_probes"]==1],
        "not_cited":[r for r in labels if not r["final_citation"]]}
    frozen = json.loads((ci.HERE.parent/"reuse-audit/historical_groups.json").read_bytes())["groups"]
    requests = {"all":by_request(windows,specs), "high":by_request(windows,frozen["high_probe"]),
                "core":by_request(windows,frozen["both"])}
    check(sum(r["labels"] for r in windows)==counts["occurrences"],"Occurrence mismatch")
    check(sum(r["n_observed"] for r in labels)==counts["occurrences"],"Version count mismatch")
    check(sum(r["labels"]>0 for r in windows)==counts["with_assumptions"],"Request mismatch")
    check(all(not r["display"] or r["provider"] and r["first_display_s"]<=r["publish_age_s"]
              for r in labels),"Invalid display timing")
    report = dict(run=ROOT.name,timeline_sha256=sha256(timeline).hexdigest(),threads=len(threads),
                  requests=requests,
                  visible_outputs=screens.total,counts=counts,occurrences=occurrence,
                  groups={k:summarize(v) for k,v in selection.items()})
    save("inventory.csv",labels)
    save("inventory-probes.csv",windows)
    (HERE/"inventory.json").write_text(json.dumps(report,indent=2,sort_keys=True)+"\n")
    print(counts,occurrence)
    for k,group in report["groups"].items():
        print(k,group["versions"],group["unique"],group["same_body"],group["displayed_same_body"])


if __name__=="__main__":
    main()

