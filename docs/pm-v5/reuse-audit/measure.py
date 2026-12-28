"""Offline evidence audit for the Refine reuse-001 baseline, Python 3.10+.

Run from the worktree root, passing the campaign as the only argument.
Print metadata and IDs only. Expects one append-only selection history, with
all selected versions submitted through the queue. No model or prover needed.
"""
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path


def digest(obj, suffix=""):
    text = json.dumps(obj, sort_keys=True, ensure_ascii=False) + suffix
    return hashlib.sha256(text.encode()).hexdigest()


def uncomment(text):
    while True:
        text, count = re.subn(r"\(\*(?:(?!\(\*|\*\)).)*\*\)", " ", text, flags=re.S)
        if not count:
            return text


def tokens(text):
    return set(re.findall(r"[\w']+", uncomment(text)))


def declarations(text):
    return set(re.findall(r"(?m)^\s*(?:lemma|theorem|corollary|lemmas)\s+([\w']+)", uncomment(text)))


def verified_import(d):
    return d["choice"] == "import" and any(
        o["current"] and o["version_match"] and o["verification"] in ("passed", "verified")
        for o in d["outcomes"])


def library_audit(sel, final, events, decisions, names):
    catalog = {"Library_" + digest(lib): lib for item in sel.values() for lib in item.get("libraries", [])}
    published = defaultdict(list)
    submits, accepts, retrieved, reads = {}, {}, defaultdict(list), defaultdict(list)
    for e in events:
        kind, stamp = e["event_type"], e["utc_ns"]
        if kind == "selection_committed":
            for t in e["added"]:
                accepts[t] = stamp
                for lib in sel[t].get("libraries", []):
                    published["Library_" + digest(lib)].append(t)
        if kind == "job_submitted":
            submits[e["job_id"]] = stamp
        if kind == "retrieved":
            for t in e["target_ids"]:
                for h in e["hits"]:
                    if h["state"] == "selected":
                        retrieved[t, e["thread_id"], h["id"], h["version"]].append(stamp)
        if kind == "library_read":
            for t in e["target_ids"]:
                reads[t, e["thread_id"], e["provider"]].append(stamp)

    attribution = defaultdict(list)
    current = [d for d in decisions if not d["superseded"] and any(o["current"] for o in d["outcomes"])]
    for d in current:
        if verified_import(d):
            attribution[d["target"], d["provider"]].append(d)

    stats = {}
    for source in ("board_exchange", "library_retrieval", "direct_message", "shared_file"):
        rows = [d for d in current if source in d["sources"]]
        stats[source] = dict(current_decisions=len(rows), choices=Counter(d["choice"] for d in rows),
                             targets=len({d["target"] for d in rows}),
                             edges=len({(d["target"], d["provider"]) for d in rows if verified_import(d)}))
    groups = defaultdict(set)
    detail = []
    for t, item in sel.items():
        start, actor = submits[final[t]["job"]], final[t]["submit_thread"]
        body = tokens(item["proof"])
        text = body | tokens(item["aux"])
        for p in item["imports"] + ["Library_" + digest(lib) for lib in item.get("libraries", [])]:
            pair = t,p
            rows = attribution.get(pair, [])
            def mark(label):
                groups[label].add(pair)
            labels = {x for d in rows for x in d["sources"]}
            if "library_retrieval" in labels:
                mark("claims_retrieval")
            if rows:
                mark("attributed")
            for kind in ("retrieved", "library_read", "worker_handoff"):
                if any(kind in d["observed"] for d in rows):
                    mark(kind + "_same_attempt")
            islib = p in catalog
            version = p[8:] if islib else digest(sel[p], "\n")
            if any(stamp < start for stamp in retrieved[t,actor,p,version]):
                mark("prior_find_hit")
            if not islib:
                mark("provider")
                if names[p] in text:
                    mark("provider_statement_name")
                if declarations(sel[p]["aux"]) & text:
                    mark("provider_aux_name")
                continue
            mark("library")
            first = published[p][0]
            previous = accepts[first] < accepts[t]
            mark("later_batch" if previous else "first_batch")
            if previous and final[first]["submitter"] != final[t]["submitter"]:
                mark("later_cross_role")
            if accepts[first] < start:
                mark("published_before_submit")
            if any(stamp < start for stamp in reads[t,actor,p]):
                mark("prior_read")
            decl = declarations(catalog[p]["aux"])
            if decl & body:
                mark("proof_name")
            if decl & text:
                mark("proof_or_aux_name")
            detail.append(dict(target=t, library=p, first=first, names=sorted(decl & text),
                               proof_names=sorted(decl & body), declared=sorted(labels),
                               linked_read=pair in groups["library_read_same_attempt"]))
    assert set(attribution) <= groups["provider"] | groups["library"]
    groups["claimed_provider"] = groups["provider"] & groups["claims_retrieval"]
    groups["claimed_library"] = groups["library"] & groups["claims_retrieval"]
    def summary(group):
        return dict(edges=len(group), targets=len({t for t,p in group}), providers=len({p for t,p in group}),
                    overlaps={k:len(v & group) for k,v in groups.items()})
    combinations = Counter("+".join(sorted({x for row in rows for x in row["sources"]}))
                           for rows in attribution.values())
    return dict(by_source=stats, source_combinations=combinations, distinct_libraries=len(catalog),
                multiple_targets=sum(len(ts)>1 for ts in published.values()),
                multiple_submitters=sum(len({final[t]["submitter"] for t in ts})>1 for ts in published.values()),
                multiple_batches=sum(len({accepts[t] for t in ts})>1 for ts in published.values()),
                groups={name:summary(group) for name,group in groups.items()}, references=detail)


def audit_board(s, sel, events, final):
    """Use ownership at request time and match reciprocal receipts independently of task IDs."""
    from functools import lru_cache

    def kind(tag):
        return [e for e in events if e['event_type'] == tag]

    board = json.loads((s/'work/state/refine/board.json').read_bytes())
    spec = json.loads((s/'task/benchmark.json').read_bytes())
    names = {c['id']: c['name'] for c in spec['contracts']}
    jobs = {e['job_id']: e for e in kind('job_submitted')}
    accepted = {e['native_run_id']:e['utc_ns'] for e in kind('selection_committed')}
    submitted = {k:jobs[t['job']]['utc_ns'] for k,t in final.items()}

    @lru_cache(None)
    def deps(k):
        return set(sel[k]['imports']).union(*(deps(p) for p in sel[k]['imports']))

    def named(k,p):
        return bool(re.search(r"(?<![\w'])"+re.escape(names[p])+r"(?![\w'])",uncomment(sel[k]['aux']+'\n'+sel[k]['proof'])))

    # This archive contains no retirement or replacements, so reversing assigns is exact.
    assert not kind('board_retire') and not any(e['removed'] or e['replaced'] for e in kind('selection_committed'))
    owners = board['owners'].copy()
    views = defaultdict(list)
    for e in kind('board_view'):
        for seq in e['event_seqs']:
            views[seq].append(e)
    demands = []
    handoffs = []
    for e in reversed(board['events']):
        if e['action']=='assign':
            for t in e['ids']:
                assert owners[t]==e['worker']
                handoffs.append(t)
                owners[t]=e['previous']
        if e['action']!='need':
            continue
        t,p = e['ids'][0],e['provider']
        assert owners[t]==e['worker']
        start = round(e['time']*1e9)
        answer = accepted[final[p]['run']]
        readers = sorted({v['agent_id'] for v in views[e['seq']] if start<v['utc_ns']<answer and v['agent_id']})
        direct = p in sel[t]['imports']
        demands.append(dict(seq=e['seq'],consumer=t,provider=p,requester=owners[t],owner=owners[p],
                            cross_role=owners[t]!=owners[p],direct=direct,transitive_only=not direct and p in deps(t),
                            explicit=direct and named(t,p),before_provider_accept=start<answer,
                            before_consumer_submit=start<submitted[t],before_provider_submit=start<submitted[p],
                            provider_owner_view=owners[p] in readers,other_view=any(v!=owners[t] for v in readers)))
    def demand_summary(rows):
        return dict(requests=len(rows),consumers=len({r['consumer'] for r in rows}),
                    providers=len({r['provider'] for r in rows}),
                    direct_consumers=len({r['consumer'] for r in rows if r['direct']}),
                    **{k:sum(r[k] for r in rows) for k in ('direct','transitive_only','explicit',
                        'before_provider_accept','before_provider_submit','before_consumer_submit',
                        'provider_owner_view','other_view')})

    ex = kind('peer_exchange')
    sends = {e['reference_hash']:e for e in ex if e['action']=='send'}
    assert len(sends)==sum(e['action']=='send' for e in ex)
    recvs = [e for e in ex if e['action']=='receive']
    recv_by_hash = defaultdict(list)
    for r in recvs:
        a = sends.get(r['reference_hash'])
        if (a and a['agent_id']==r['peer'] and a['peer']==r['agent_id'] and a['utc_ns']<r['utc_ns']):
            recv_by_hash[r['reference_hash']].append(r)

    matched = []
    strict, cross, early = set(), set(), set()
    for h,rows in recv_by_hash.items():
        a = sends[h]
        p = a['target_ids'][0]
        for r in rows:
            k = r['target_ids'][0]
            (strict if k==p else cross).add(h)
            if r['utc_ns']<submitted[k]:
                early.add(h)
            matched.append(dict(ref=h[:12],sender=a['agent_id'],recipient=r['agent_id'],
                                sent_target=p,received_target=k,received_before_submission=r['utc_ns']<submitted[k],
                                sender_in_receiver_imports=p in sel[k]['imports'],receiver_in_sender_imports=k in sel[p]['imports']))
    dec = json.loads((s/'analysis/collaboration_details.json').read_bytes())['details']['decisions']
    helper = {e['event_id']:e for e in kind('helper_decision')}
    direct_dec = [r for r in dec if 'direct_message' in r['sources']]
    linked=[]
    trace_counts=Counter()
    linked_targets=defaultdict(set)
    attributed_edges=set()
    receipt_edges=set()
    named_edges=set()
    for d in direct_dec:
        current_import = not d["superseded"] and verified_import(d)
        edge=d['target'],d['provider']
        if current_import:
            attributed_edges.add(edge)
        h = d['reference_hash']
        e = helper[d['event_id']]
        if h not in recv_by_hash:
            continue
        trace_counts['ref_seen']+=1
        prev=[r for r in recv_by_hash[h] if r['agent_id']==d['agent_id'] and r['thread_id']==d['thread_id']
              and r['target_ids']==[d['target']] and r['utc_ns']<e['utc_ns']]
        if not prev:
            continue
        trace_counts['same_recipient_thread_and_target_before_decision']+=1
        linked_targets['prior_receipt'].add(d['target'])
        if any(r['attempt_id']==d['attempt_id'] for r in prev):
            trace_counts['same_attempt']+=1
        if d['superseded'] or not any(o['current'] for o in d['outcomes']):
            continue
        trace_counts['current_decision']+=1
        linked_targets['current_decision'].add(d['target'])
        if verified_import(d):
            linked.append(dict(target=d["target"], provider=d["provider"], name=d["name"], event=d["event_id"], ref=h[:12]))
            trace_counts['current_import_matching_version']+=1
            linked_targets['current_import_matching_version'].add(d['target'])
            receipt_edges.add(edge)
            if sends[h]['target_ids']!=[d['target']]:
                trace_counts['current_import_cross_task']+=1
            if d['name'] and re.search(r"(?<![\w'])"+re.escape(d['name'])+r"(?![\w'])",
                                       uncomment(sel[d['target']]['aux']+'\n'+sel[d['target']]['proof'])):
                trace_counts['current_import_with_explicit_name']+=1
                named_edges.add(edge)
    return dict(board=dict(shares=len(kind('board_share')), draft_reads=len(kind('draft_read')), all=demand_summary(demands),cross=demand_summary([r for r in demands if r['cross_role']]),
                           assignment_events=len(kind('board_assign')),transfers=len(handoffs),transferred_targets=len(set(handoffs)),
                           details=demands[::-1]),
                messages=dict(imports=linked,sends=len(sends),receive_events=len(recvs),paired_receive_events=len(matched),
                              unique_matched=len(recv_by_hash),unique_same_task=len(strict),unique_cross_task_only=len(cross-strict),
                              no_receipt=len(sends)-len(recv_by_hash),before_submit_unique_refs=len(early),
                              distinct_recipient_targets=len({r['received_target'] for r in matched}),
                              distinct_recipient_targets_before_submission=len({r['received_target'] for r in matched if r['received_before_submission']}),
                              cross_task_pairs_imported=len({(r['received_target'],r['sent_target']) for r in matched if r['sender_in_receiver_imports']}),
                              current_declared_import_edges=len(attributed_edges),
                              current_import_edges_with_receipt=len(receipt_edges), current_import_edges_with_receipt_and_name=len(named_edges),
                              decisions_with_message_source=len(direct_dec),decision_evidence=dict(trace_counts),
                              strict_original_decisions=sum('paired_message_receipt' in d['observed'] for d in direct_dec),
                              target_sets={k:sorted(v) for k,v in linked_targets.items()},details=matched))


def file_audit(s, sel, events, final):
    """Match a previous cross-role file offer to a read before the final submission."""

    submits, starts, widths, offers = {}, {}, {}, defaultdict(list)
    reads, roles = [], set()
    for i, e in enumerate(events):
        kind = e['event_type']
        if kind == 'job_submitted':
            submits[e['job_id']] = i
        elif kind == 'native_started' and not e.get('job_id'):
            starts[e['native_run_id']] = i
        elif kind == 'proof_file':
            target, actor, sha = e['target_ids'][0], e['agent_id'], e['file_hash']
            if actor:
                roles.add(actor)
            if e['action'] == 'offer':
                offers[target, sha].append(e)
            elif e['action'] == 'read':
                prev = [o for o in offers[target, sha] if actor and o['agent_id'] and o['agent_id'] != actor]
                reads.append((i, e, prev))
            widths[sha] = e['file_bytes']
    by_sha = defaultdict(list)
    work = s / 'work'
    for role in sorted(roles):
        if (work/role).parent != work or (work/role).is_symlink() or role in ('.','..','state'):
            continue
        for path in (work / role).rglob('*'):
            if path.is_file() and not path.is_symlink() and path.stat().st_size in widths.values():
                key = hashlib.sha256(path.read_bytes()).hexdigest()
                if key in widths:
                    by_sha[key].append(path)
    def identify(sha, item, target):
        if not by_sha[sha]:
            return 'unavailable'
        data = by_sha[sha][0].read_bytes()
        text = data.decode(errors='replace').strip()
        if text and text in item['aux']:
            return 'aux'
        if text and text in item['proof']:
            return 'proof'
        if text and any(text in lib['aux'] for lib in item.get('libraries', [])):
            return 'library_aux'
        try:
            obj = json.loads(data)
        except ValueError:
            return 'unmatched'
        if obj in item.get('libraries', []):
            return 'descriptor'
        if isinstance(obj, dict) and (item == obj or item == obj.get(target)):
            return 'candidate'
        return 'unmatched'
    evidence, stages, all_roles = defaultdict(dict), defaultdict(list), Counter()
    for i, e, prev in reads:
        target, sha = e['target_ids'][0], e['file_hash']
        stages['read'].append(e)
        row = final.get(target)
        if not row or not prev:
            continue
        boundary = submits.get(row['job']) if row['job'] else starts.get(row['run'])
        if boundary is None or i >= boundary:
            continue
        stages['cross_role_pre_submit'].append(e)
        if e['candidate_version'] and e['candidate_version'] == row['version']:
            stages['cross_role_version_bound'].append(e)
        match = identify(sha, sel[target], target)
        all_roles[match] += 1
        if match in ('unavailable', 'unmatched'):
            continue
        stages['cross_role_content'].append(e)
        if e['agent_id'] != row['submitter']:
            continue
        stages['submitter_content'].append(e)
        entry = dict(file_sha256=sha, offerers=sorted({o['agent_id'] for o in prev}),
                     read_event=e['event_id'], offer_events=[o['event_id'] for o in prev],
                     match=match, binding=e['match'])
        evidence[target][sha] = entry
    by_target = {}
    for target, rows in sorted(evidence.items()):
        data = sel[target]['aux'].encode()
        covered = bytearray(len(data))
        mentions = set()
        for sha, entry in rows.items():
            if entry['match'] == 'aux':
                fragment = by_sha[sha][0].read_bytes().strip()
                entry["lemma_names"] = sorted(declarations(fragment.decode()))
                mentions.update(set(entry["lemma_names"]) & tokens(sel[target]['proof']))
                start = data.index(fragment)
                covered[start:start+len(fragment)] = b'\x01' * len(fragment)
                entry.update(offset=start, length=len(fragment), occurrences=data.count(fragment))
        by_target[target] = dict(submitter=final[target]['submitter'], aux_covered=sum(covered), proof_mentions=sorted(mentions),
                                 aux_total=len(data), unique_files=len(rows),
                                 matches=dict(Counter(r['match'] for r in rows.values())),
                                 files=list(rows.values()))
    def summary(rows):
        return dict(reads=len(rows), distinct_targets=len({e['target_ids'][0] for e in rows}),
                    targets=sorted({e['target_ids'][0] for e in rows}),
                    file_target_pairs=len({(e['target_ids'][0], e['file_hash']) for e in rows}),
                    bindings=dict(Counter(e['match'] for e in rows)))
    return dict(stages={k:summary(v) for k,v in stages.items()},
                cross_role_matches_by_read=dict(all_roles), by_target=by_target,
                submitter_aux_bytes=sum(r['aux_covered'] for r in by_target.values()),
                all_aux_bytes=sum(len(v['aux'].encode()) for v in sel.values()))



def indirect_library(sel, decisions):
    """Count indirect name matches separately from descriptor edges."""
    from functools import lru_cache

    direct = {k:{"Library_" + digest(lib) for lib in item.get("libraries", [])}
              for k,item in sel.items()}
    catalog = {"Library_" + digest(lib):lib for item in sel.values() for lib in item.get("libraries", [])}
    names = {}
    for key, lib in catalog.items():
        text = uncomment(lib["aux"])
        defs = re.findall(r"(?m)^\s*definition\s+([\w']+)", text)
        names[key] = declarations(text) | set(defs) | {n+"_def" for n in defs}

    @lru_cache(None)
    def closure(t):
        return direct[t].union(*(closure(p) for p in sel[t]["imports"]))

    qualified = defaultdict(list)
    for row in decisions:
        lib = row["provider"]
        if (row["choice"] == "import" and not row["superseded"] and lib in catalog
                and row["version"] == lib[8:] and any(o["current"] for o in row["outcomes"])):
            qualified[row["target"],lib].append(row)

    trace = []
    for t,item in sel.items():
        text = tokens(item["aux"]) | tokens(item["proof"])
        for lib in sorted(closure(t)-direct[t]):
            via = [p for p in item["imports"] if lib in closure(p)]
            relevant = names[lib] & text
            decisions_here = qualified[t,lib]
            if relevant or decisions_here:
                same_name = sorted({d["name"] for d in decisions_here if d["name"]
                                    and {d["name"], d["name"]+"_def"} & relevant})
                trace.append(dict(target=t, library=lib, via=via,
                                  text_names=sorted(relevant), decisions=len(decisions_here),
                                  named_decisions=same_name))
    matches = [r for r in trace if r["text_names"]]
    both = [r for r in matches if r["named_decisions"]]
    return dict(name_edges=len(matches), name_targets=len({r["target"] for r in matches}),
                decision_name_edges=len(both), decision_name_targets=len({r["target"] for r in both}),
                distinct_extra_targets=len({r["target"] for r in both if not direct[r["target"]]}),
                evidence=trace)


def overlap(report, sel, final):
    # Counts express observations on a target, never mutually exclusive causal shares.
    board = {r["consumer"] for r in report["board"]["details"] if r["cross_role"] and r["explicit"]}
    library = {r["target"] for r in report["library"]["references"] if r["names"]
               and final[r["target"]]["submitter"] != final[r["first"]]["submitter"]
               and final[r["target"]]["run"] != final[r["first"]]["run"]}
    files = set(report["files"]["by_target"])
    messages = set(report["messages"]["target_sets"]["current_decision"])
    top = sorted(sel, key=lambda t: -len(sel[t]["aux"].encode()))[:10]
    sets = dict(board=board, library=library, files=files, messages=messages)
    return {k:dict(count=len(ts), targets=sorted(ts), large_aux=sum(t in ts for t in top),
                   overlap={j:len(ts & us) for j,us in sets.items()}) for k,ts in sets.items()}


def reference_audit(s, decisions, events, sel):
    """Cross-check the archived c0080 shell manifest without executing it or exposing tokens."""
    def ref(text):
        return hashlib.sha256(text.encode()).hexdigest()

    files = {ref(e["event_id"]): e for e in events if e["event_type"] == "proof_file"}
    sends, receives = {}, defaultdict(list)
    for e in events:
        if e["event_type"] != "peer_exchange":
            continue
        if e["action"] == "send":
            sends[e["reference_hash"]] = e
        else:
            receives[e["reference_hash"]].append(e)

    def classify(rows):
        return Counter("message" if h in sends else "file" if h in files else "other" if h else "none"
                       for h in (d["reference_hash"] for d in rows))

    current = [d for d in decisions if not d["superseded"] and any(o["current"] for o in d["outcomes"])]
    template = [d for d in current if d["choice"] == "template" and "shared_file" in d["sources"]]
    sample = [d for d in template if d["target"] == "c0080" and "direct_message" in d["sources"]]
    manifest, last_ids = [], set()
    for line in (s/"work/main/r80").read_text().splitlines():
        path, exchange, receipt, *extra = line.split()
        file_event = files[ref(receipt)]
        msg = sends[ref(exchange)]
        assert file_event["action"] == "read" and file_event["agent_id"] == "main"
        assert file_event["target_ids"] == msg["target_ids"] == ["c0080"]
        assert msg["peer"] == "main" and any(
            r["agent_id"] == msg["peer"] and r["peer"] == msg["agent_id"]
            and r["target_ids"] == ["c0080"] and r["utc_ns"] > msg["utc_ns"]
            for r in receives[ref(exchange)])
        archive = (s/"work"/path).resolve()
        assert archive.is_relative_to((s/"work").resolve())
        raw = archive.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == file_event["file_hash"]
        last_ids.add(ref(extra[-1] if extra else receipt))
        manifest.append(dict(file_event=file_event["event_id"], message_ref=ref(exchange)[:12],
                             sender=msg["agent_id"], in_aux=raw.strip() in sel["c0080"]["aux"].encode()))
    assert len({e["message_ref"] for e in manifest}) == len(manifest)
    return dict(decisions=len(decisions), current=len(current), verified_imports=sum(map(verified_import,current)),
                event_counts=Counter(e["event_type"] for e in events if e["event_type"] in
                                     ("board_view","library_read","board_share","draft_read","proof_file")),
                file_offers=sum(e["action"]=="offer" for e in files.values()),
                references={k:classify([d for d in current if k in d["sources"]])
                            for k in ("shared_file","direct_message")},
                file_templates=Counter(d["target"] for d in template),
                c0080=dict(manifest=manifest, both_channels=classify(sample),
                           last_ref_matches=sum(d["reference_hash"] in last_ids for d in sample)))


def provider_helpers(sel, report, final, events):
    """Measure ordinary provider helper references separately from the benchmark theorem."""
    needs = {(r["consumer"], r["provider"]) for r in report["board"]["details"] if r["cross_role"]}
    messages = defaultdict(set)
    for r in report["messages"]["imports"]:
        messages[r["target"], r["provider"]].add(r["name"])
    submits = {e["job_id"]: e["utc_ns"] for e in events if e["event_type"] == "job_submitted"}
    results = defaultdict(set)
    versions = {p: digest(row, "\n") for p,row in sel.items()}
    for e in events:
        if e["event_type"] != "retrieved":
            continue
        for t in e["target_ids"]:
            if (t not in final or final[t]["submit_thread"] != e["thread_id"]
                    or e["utc_ns"] >= submits[final[t]["job"]]):
                continue
            for h in e["hits"]:
                if h["state"] == "selected" and h["id"] in versions and versions[h["id"]] == h["version"]:
                    results[t,h["id"]].add(h.get("name"))
    links = []
    for t,item in sel.items():
        used = tokens(item["aux"]) | tokens(item["proof"])
        for p in item["imports"]:
            helpers = used & declarations(sel[p]["aux"])
            if helpers:
                links.append(dict(target=t, provider=p, names=sorted(helpers),
                                  cross_role=final[t]["submitter"] != final[p]["submitter"],
                                  requested=(t,p) in needs,
                                  prior_find_names=sorted(results[t,p] & helpers),
                                  message_names=sorted(messages[t,p] & helpers)))
    return dict(edges=len(links), targets=len({r["target"] for r in links}),
                name_target_provider_triples=sum(len(r["names"]) for r in links),
                signals={key:sum(bool(r[key]) for r in links)
                         for key in ("cross_role", "requested", "prior_find_names", "message_names")},
                details=links)


def main(s):
    def read(name):
        return json.loads((s/name).read_bytes())
    sel = read("work/state/refine/selected.json")
    assert sel == read("log/cutoff/selected.json")
    analysis = read("analysis/collaboration_details.json")
    final = analysis["details"]["final"]
    decisions = analysis["details"]["decisions"]
    assert set(sel) == set(final) and all(digest(v) == final[t]["version"] for t,v in sel.items())
    names = {c["id"]: c["name"] for c in read("task/benchmark.json")["contracts"]}
    events = list(map(json.loads, (s/"log/timeline.jsonl").read_bytes().splitlines()))
    assert len(events) == len({e["event_id"] for e in events})
    assert {e["event_id"] for e in events if e["event_type"]=="helper_decision"} == {d["event_id"] for d in decisions}
    report = audit_board(s, sel, events, final)
    report["campaign"] = s.name
    report["targets"] = len(sel)
    report["library"] = library_audit(sel, final, events, decisions, names)
    report["files"] = file_audit(s, sel, events, final)
    report["native_envelopes"] = {k:analysis["native_messages"][k] for k in ("send_calls", "inbox_records")}
    report["indirect_library"] = indirect_library(sel, decisions)
    report["overlap"] = overlap(report, sel, final)
    report["reference_audit"] = reference_audit(s, decisions, events, sel)
    report["provider_helpers"] = provider_helpers(sel, report, final, events)
    report["decision_links"] = analysis["knowledge"]["links"]
    assert report["provider_helpers"]["edges"] == report["library"]["groups"]["provider_aux_name"]["edges"]
    assert len(sel) == len(names) and set(sel) == set(names)
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
