"""Target-centred evidence graph. Edges are observations, not exclusive credit."""
from collections import Counter, defaultdict
from statistics import median

from .. import knowledge
from ..work import usage_examples as syntax
from . import fragments
from .access import AccessHistory


def delta(start, end):
    if start is not None and end is not None and end >= start:
        return round(end-start, 3)


def different(a, b):
    return bool(a and b and a != b)


def target_of(event):
    ids = event.get("target_ids") or []
    return event.get("logical_target") or (ids[0] if len(ids) == 1 else None)


def provider_owners(events, owners):
    """Undo board commits, not model messages. Decline unverifiable legacy reconstructions."""
    current = dict(owners)
    output = {}
    for e in sorted((e for e in events if e["event_type"].startswith("board_") and "seq" in e),
                    key=lambda e:e["seq"], reverse=True):
        kind = e["event_type"]
        if kind == "board_need":
            output[e["event_id"]] = current.get(e["provider"])
        elif kind in ("board_assign", "board_retire"):
            for t in e["target_ids"]:
                current[t] = e["previous"] if kind == "board_assign" else e["worker"]
        elif kind == "board_plan" and e.get("plan_hash") == knowledge._digest(current):
            return output
    return {}


def index(events, selected):
    """Trace each surviving version back to the submitter, not a queue worker."""
    jobs, starts, checks, current = {}, {}, {}, {}
    for pos, e in enumerate(events):
        kind = e["event_type"]
        run = e.get("native_run_id")
        if kind == "job_submitted":
            jobs[e["job_id"]] = pos
        elif kind == "native_started" and e["operation"] in ("check", "check-batch"):
            starts[run] = jobs.get(e["job_id"]) if e.get("job_id") else pos
        elif kind == "native_finished":
            checks[run] = e
        elif kind == "selection_committed":
            verdict = checks.get(run, {})
            if run not in starts:
                raise ValueError(f"Missing check start for {run}")
            for t in e["removed"]:
                current.pop(t, None)
            for t in e["added"]+e["replaced"]:
                if not (verdict.get("status") == "passed" or
                        verdict.get("status") == "partial" and t in (verdict.get("verified") or [])):
                    raise ValueError(f"No successful check for {run}/{t}")
                if t not in verdict["target_ids"]:
                    raise ValueError("Verdict does not contain selected goal")
                submit = starts.get(run)
                if submit is not None and t not in events[submit]["target_ids"]:
                    raise ValueError("Submission does not contain selected goal")
                current[t] = dict(commit=pos, submit=submit, version=e["versions"][t], run=run)
    if {t:v["version"] for t, v in current.items()} != {t:knowledge._digest(item) for t, item in selected.items()}:
        raise ValueError("Selection differs from the recorded versions")
    return current


class Report:
    def __init__(self, *, events, selected, contracts, owners, work, groups, clock, provenance):
        self.events, self.selected, self.clock = events, selected, clock
        self.current = index(events, selected)
        self.contracts = contracts
        self.edges = []
        self.groups = groups
        self.provenance = provenance
        self.stats = Counter()
        self.agents = defaultdict(Counter)
        self.targets = {t:dict(id=t, accepted=t in selected, owner=owners.get(t), probes=0,
                               submitter=None, first_probe_s=None, accepted_s=None,
                               levels={}, channels={}, evidence=Counter()) for t in contracts}
        self.work = work
        self.files = fragments.recover(work, events)
        self.positions = {e["event_id"]:i for i, e in enumerate(events)}
        self.owners = provider_owners(events, owners)
        self.by_role = defaultdict(list)
        self.reads = defaultdict(list)
        self.pairs = defaultdict(list)
        self.exchanges = defaultdict(set)
        self.deliveries = defaultdict(list)
        self.requests = []
        self.flow = []
        self.decisions = []

    def submitter(self, t):
        i = self.current.get(t, {}).get("submit")
        return self.events[i] if i is not None else {}

    def before(self, t, i):
        end = self.current.get(t, {}).get("submit")
        return end is not None and i < end

    def received(self, t, i):
        thread = self.events[i].get("thread_id")
        return bool(thread and self.before(t, i) and self.submitter(t).get("thread_id") == thread)

    def edge(self, i, t, relation, source, destination, *, channel=None, level=None, grade=None, **extra):
        e = self.events[i]
        at = self.clock(e)
        row = dict(seq=i, event_id=e["event_id"], at_s=at, target=t, actor=e.get("agent_id"),
                   thread=e.get("thread_id"), attempt=e.get("attempt_id"), source=source,
                   relation=relation, destination=destination, level=level, channel=channel, grade=grade, **extra)
        self.edges.append(row)
        if t in self.targets:
            goal = self.targets[t]
            for field, tag in (("levels", level), ("channels", channel)):
                if tag and (tag not in goal[field] or goal[field][tag]["seq"] > i):
                    goal[field][tag] = dict(seq=i, at_s=at, event=e["event_id"])
            goal["evidence"][relation] += 1

    def timeline(self):
        sent, shares, offers, complete = {}, {}, defaultdict(list), {}
        active_needs = {}
        views = defaultdict(set)
        probe_started = {}
        for i, e in enumerate(self.events):
            kind, t, actor = e["event_type"], target_of(e), e.get("agent_id")
            agent = "agent:"+str(actor)
            node = "target:"+str(t)
            goal = self.targets.get(t)
            if actor == "reconstruction" and kind.startswith("probe_"):
                self.stats["reconstruction_probes"] += int(kind == "probe_finished")
                continue
            if kind == "probe_queued":
                probe_started[e["probe_id"]] = i
            if kind == "probe_finished" and goal and e.get("probe_purpose") in ("proof", "helper"):
                if e["status"] in ("service_lost", "unavailable"):
                    self.stats["unavailable_probes"] += 1
                    continue
                start = probe_started.get(e["probe_id"], i)
                self.by_role[t, actor].append(start)
                self.agents[actor or "unknown"]["proof_probes"] += 1
                goal["probes"] += 1
                if goal["probes"] == 1:
                    goal["first_probe_s"] = self.clock(self.events[start])
                self.edge(start, t, "explored", agent, node, probe=e["probe_id"], status=e["status"],
                          finished=e["event_id"], context=e.get("context_hash"), request=e.get("request_hash"))
            elif kind == "job_submitted":
                for k in e["target_ids"]:
                    self.edge(i, k, "submitted", agent, "job:"+e["job_id"], candidate=e.get("candidate"))
            elif kind == "native_started" and e.get("job_id") and e.get("operation") in ("check", "check-batch"):
                self.edge(i, None, "checked", "job:"+e["job_id"], "check:"+e["native_run_id"])
            elif kind == "selection_committed":
                for k in e["removed"]:
                    self.edge(i, k, "removed", "check:"+e["native_run_id"], "target:"+k)
                for k in e["added"]+e["replaced"]:
                    self.edge(i, k, "accepted", "check:"+e["native_run_id"], "target:"+k,
                              version=e["versions"][k], current=self.current.get(k, {}).get("commit") == i)
            elif kind == "board_view":
                for seq in e["event_seqs"]:
                    views[seq].add((i, actor))
            elif kind == "board_need":
                provider = e["provider"]
                owner = e.get("provider_owner") or self.owners.get(e["event_id"])
                cross = different(owner, e["worker"])
                self.requests.append(dict(seq=i, consumer=t, provider=provider, requester=e["worker"],
                                          owner=owner, cross_role=cross))
                active_needs.setdefault((t, provider), []).append(self.requests[-1])
                self.edge(i, t, "requested", node, "target:"+provider, level="L2" if cross else None,
                          channel="board", grade="E0", provider_owner=owner)
            elif kind == "board_unneed":
                for r in active_needs.pop((t, e["provider"]), []):
                    r["withdrawn"] = i
            elif kind == "board_share":
                shares[t, e["version"]] = i
            elif kind == "draft_read":
                prev = shares.get((e["provider"], e["version"]))
                if prev is not None and different(self.events[prev]["worker"], actor):
                    self.edge(i, t, "draft_read", "draft:"+e["version"], agent, level="L3", channel="board",
                              grade="E1", origin=self.events[prev]["event_id"], provider=e["provider"])
            elif kind == "peer_exchange":
                ref = e["reference_hash"]
                if e["action"] == "send":
                    if ref in sent:
                        raise ValueError("Duplicate exchange ID")
                    sent[ref] = i
                    self.edge(i, t, "sent", agent, "message:"+ref, channel="message")
                elif ref in sent:
                    src = self.events[sent[ref]]
                    if src.get("agent_id") != e["peer"] or src["peer"] != actor or not different(actor, e["peer"]):
                        self.stats["mismatched_receivers"] += 1
                        continue
                    provider = target_of(src)
                    self.exchanges[ref].add(t == provider)
                    self.pairs[ref, t, e.get("thread_id")].append(i)
                    self.edge(i, t, "received", "message:"+ref, agent, channel="message", grade="E1",
                              sender_target=provider, sender=e["peer"], send=src["event_id"])
                    if self.received(t, i):
                        goal["message_before_submission"] = True
                else:
                    self.stats["unpaired_receives"] += 1
            elif kind == "proof_file":
                h = e["file_hash"]
                if e["action"] == "offer":
                    offers[t, h].append(i)
                    self.edge(i, t, "offered", agent, "file:"+h, channel="file")
                else:
                    prior = [k for k in offers[t, h] if different(actor, self.events[k].get("agent_id"))]
                    if prior:
                        self.edge(i, t, "file_read", "file:"+h, agent, channel="file", grade="E1",
                                  offers=[self.events[k]["event_id"] for k in prior])
                        if self.received(t, i):
                            self.deliveries[t, h].append((i, prior, "file"))
            elif kind.startswith("board_assist_"):
                op = kind[len("board_assist_"):]
                task = "obligation:"+e["assist_id"]
                self.edge(i, t, op, node if op == "create" else agent, task, channel="board", level="L4",
                          grade="E1" if op == "complete" else "E0", helper=e.get("helper"),
                          context=e.get("context_version"), file=e.get("file_hash"), probe=e.get("probe"))
                if op in ("cancel", "stale", "reject"):
                    complete.pop(task, None)
                if op == "complete":
                    complete[task] = i
                if op == "integrate" and task in complete and self.received(t, i):
                    k = complete[task]
                    prev = self.events[k]
                    if (different(prev.get("agent_id"), actor) and target_of(prev) == t
                            and prev.get("helper") == prev["agent_id"] and e.get("owner") == actor
                            and prev.get("statement_hash") == e.get("statement_hash")
                            and e.get("context_version") == prev.get("context_version")
                            and prev["file_hash"] == e["file_hash"]):
                        self.deliveries[t, e["file_hash"]].append((i, [k], "assist"))
            elif kind in ("provider_read", "library_read", "retrieved"):
                channel = "provider" if kind == "provider_read" else "library"
                hits = e["hits"] if kind == "retrieved" else [dict(id=e["provider"], version=e["version"], state="selected")]
                self.stats["retrievals" if kind == "retrieved" else kind] += 1
                if "output_bytes" in e:
                    self.stats["reported_output_bytes"] += e["output_bytes"]
                if kind == "retrieved" and "output_bytes" in e:
                    self.stats["retrievals_with_bytes"] += 1
                for hit in hits:
                    if hit.get("state") == "selected" and hit.get("version") and goal:
                        self.reads[t, hit["id"], hit["version"]].append((i, hit.get("name"), channel))
        self.stats.update(message_sends=len(sent), paired_sends=len(self.exchanges),
                          paired_only_across_targets=sum(True not in v for v in self.exchanges.values()))
        self.dependencies(views)

    def dependencies(self, views):
        for r in self.requests:
            i, t, p = r["seq"], r["consumer"], r["provider"]
            request = self.events[i]
            end = r.get("withdrawn", len(self.events))
            commit = self.current.get(p, {}).get("commit")
            r.update(event=request["event_id"], requested_s=self.clock(request), already_available=(
                commit is not None and commit < i))
            view = min((k for k, role in views[request["seq"]] if role and role == r["owner"] and i < k < end), default=None)
            if view is not None:
                self.edge(view, t, "request_shown", "target:"+p, "agent:"+r["owner"],
                          channel="board", grade="E1", request=request["event_id"])
                r["view"] = self.events[view]["event_id"]
                r["view_delay_s"] = delta(r["requested_s"], self.clock(self.events[view]))
            if commit is not None and i < commit < end:
                r["fulfilled"] = self.events[commit]["event_id"]
                r["fulfill_delay_s"] = delta(r["requested_s"], self.clock(self.events[commit]))
                r["work_before_request"] = any(j < i for j in self.by_role[p, r["owner"]])
            r["direct"] = bool(commit is not None and self.before(t, i) and self.before(t, commit)
                             and p in self.selected[t]["imports"] and self.current[t]["submit"] < end
                             and self.events[self.current[t]["commit"]].get("direct_dependencies", {}).get(t, {}).get(p)
                                == knowledge._digest(self.selected[p], "\n"))
            if r["direct"] and r["cross_role"]:
                self.targets[t]["coordinated_import"] = True
                self.edge(self.current[t]["commit"], t, "requested_import", "target:"+p, "target:"+t,
                          channel="board", level="L2", grade="E3", request=request["event_id"])

    def decisions_and_reuse(self):
        # Reuse the native attempt/version/partial-verification audit.
        report = knowledge.analyze(self.events)
        choices = defaultdict(list)
        for row in report["rows"]:
            t, p = row["target"], row["provider"]
            i = self.positions[row["event_id"]]
            retained = [o for o in row["outcomes"] if o["current"] and o["verification"] in ("passed", "verified")]
            linked = bool(retained and not row["superseded"])
            imported = linked and row["choice"] == "import" and any(o["version_match"] for o in retained)
            if imported:
                choices[t, p].append(row["event_id"])
            refs = row.get("reference_hashes") or [row.get("reference_hash")]
            matched = [k for ref in refs if ref and row["thread_id"]
                     for k in self.pairs[ref, t, row["thread_id"]] if k < i]
            linked_receipt = bool(row["retrieval"] or row.get("earlier_retrieval")
                                or row.get("cross_target_retrieval") or matched
                                or set(row["observed"]) & {"provider_read", "library_read", "draft_read"})
            self.decisions.append(dict(event=row["event_id"], target=t, provider=p, choice=row["choice"],
                grade="E2" if linked_receipt else "E0", outcomes=row["outcomes"],
                receipt_link=row.get("receipt_link"), declared_retrieval=row.get("declared_retrieval_id"),
                cross_target_retrieval=row.get("cross_target_retrieval"), name=row["name"], version=row["version"],
                sources=row["sources"], link=row["link"], superseded=row["superseded"],
                candidate_retained=linked, version_bound_import=imported,
                receipts=row["evidence_events"], earlier=row.get("earlier_retrieval_ids", []),
                paired_messages=[self.events[k]["event_id"] for k in matched]))
            self.edge(i, t, "evaluated", "agent:"+str(row["agent_id"]), "knowledge:"+str(p)+"/"+str(row["name"]),
                      grade="E2" if linked_receipt else "E0",
                      choice=row["choice"], sources=row["sources"], version=row["version"])
        names, versions, publishers = {}, {}, defaultdict(list)
        for p, item in self.selected.items():
            commit = self.current[p]["commit"]
            names[p] = set(syntax._DECL.findall(syntax.mask_syntax(item["aux"])[0])) | {self.contracts[p]["name"]}
            versions[p] = knowledge._digest(item, "\n")
            publishers[p].append((commit, p))
            for lib in item.get("libraries", []):
                key = "Library_"+knowledge._digest(lib)
                names[key] = set(syntax._DECL.findall(syntax.mask_syntax(lib["aux"])[0]))
                versions[key] = key[8:]
                publishers[key].append((commit, p))
        # Only credit a read after the producer published this exact version.
        # Keep exposures even if the recipient never submits or chooses another proof.
        authors = {}
        for p, records in publishers.items():
            first = min(k for k, _ in records)
            producers = {self.submitter(x).get("agent_id") for k, x in records if k == first}
            if len(producers) == 1 and None not in producers:
                authors[p] = (first, next(iter(producers)))
        published = set()
        for (t, p, version), reads in self.reads.items():
            if p not in authors or version != versions[p]:
                continue
            first, producer = authors[p]
            for j, n, ch in reads:
                actor = self.events[j].get("agent_id")
                if first < j and different(actor, producer):
                    if p not in published:
                        self.edge(first, p, "published", "agent:"+producer, "knowledge:"+p, version=version)
                        published.add(p)
                    early = t not in self.current or self.before(t, j)
                    self.edge(j, t, "exposed", "knowledge:"+p, "agent:"+actor,
                              level="L3" if early else None, channel=ch, grade="E1", version=version, name=n)
        for t, meta in self.current.items():
            item = self.selected[t]
            final = self.submitter(t)
            commit = self.events[meta["commit"]]
            deps = commit.get("direct_dependencies", {}).get(t, {})
            codes = syntax.mask_syntax(item["aux"]+"\n"+item["proof"])[0]
            local = set(syntax._DECL.findall(codes))|{self.contracts[t]["name"]}
            owners = defaultdict(set)
            todo = list(deps)
            visited = set()
            while todo:
                p = todo.pop()
                if p in visited or p not in names:
                    continue
                visited.add(p)
                for name in names[p]:
                    owners[name].add(p)
                if p in self.selected:
                    todo.extend(self.selected[p]["imports"])
                    todo.extend("Library_"+knowledge._digest(lib) for lib in self.selected[p].get("libraries", []))
            cited = defaultdict(set)
            for q, n, _, _ in syntax._references(codes, owners, syntax._ASSUMPTION.findall(codes)):
                if n in local or len(owners[n]) != 1:
                    continue
                provider = next(iter(owners[n]))
                if q and q not in ("Arch", provider, "Goal_"+provider, "Goal_"+provider+".Arch", provider+".Arch"):
                    continue
                cited[provider].add(n)
            for p, version in deps.items():
                if versions.get(p) != version:
                    self.stats["unresolved_import_version"] += 1
                    continue
                if p not in authors:
                    continue
                first, producer = authors[p]
                if not different(producer, final.get("agent_id")) or not self.before(t, first):
                    continue
                # An earlier batch must have published the exact provider version.
                if p.startswith("Library_") and p not in commit.get("previously_published", []):
                    continue
                hits = [(j, n, ch) for j, n, ch in self.reads[t, p, version] if first < j and self.received(t, j)
                      and self.events[j].get("agent_id") == final.get("agent_id")]
                shown = sorted({j for j, n, ch in hits if n in cited[p] or (not n and cited[p])})
                main = self.contracts[p]["name"] if p in self.contracts else None
                helpers = cited[p]-{main}
                library_hits = {j for j, n, ch in hits if ch == "library" and j in shown}
                helper_hits = {j for j, n, ch in hits if j in library_hits and (n in helpers or not n and helpers)}
                if helpers:
                    self.targets[t]["named_helper"] = True
                if helper_hits:
                    self.targets[t]["named_helper_after_library"] = True
                self.flow.append(dict(target=t, provider=p, version=version, producer=producer,
                    main_named=main in cited[p], helper_names=sorted(helpers),
                    helper_library_reads=[self.events[j]["event_id"] for j in sorted(helper_hits)],
                    consumer=final["agent_id"], names=sorted(cited[p]), decisions=choices[t, p],
                    publication=self.events[first]["event_id"], accepted=commit["event_id"],
                    matching_reads=[self.events[j]["event_id"] for j in shown]))
                if p not in published:
                    self.edge(first, p, "published", "agent:"+producer, "knowledge:"+p, version=version)
                    published.add(p)
                self.edge(meta["commit"], t, "imported", "knowledge:"+p, "target:"+t,
                          level="L3", grade="E3", version=version, names=sorted(cited[p]))
                self.targets[t]["cross_role_import"] = True
                if cited[p]:
                    self.targets[t]["named_import"] = True
                if shown:
                    self.targets[t]["named_after_read"] = True
                    if library_hits:
                        self.targets[t]["named_after_library"] = True
                self.agents[producer]["provided_edges"] += 1

    def integrate(self):
        self.artifacts = []
        indices = {}
        for (t, h), evidence in self.deliveries.items():
            item = self.selected[t]
            if t not in indices:
                indices[t] = fragments.blocks(item)
            actors = {self.events[k]["agent_id"] for _, sources, _ in evidence for k in sources}
            receipts = [self.events[i] for i, _, _ in evidence]
            # assist_complete records the hashes. integrate refers to its file.
            sources = receipts+[self.events[k] for _, prior, _ in evidence for k in prior]
            descriptor = next((event for event in sources if event.get("declaration_hashes")), receipts[0])
            record = fragments.retention(descriptor, self.files.get(h), item, t, indices[t])
            matched = record["match"]
            bound = any(self.events[i].get("candidate_version") == self.current[t]["version"] for i, _, _ in evidence)
            structured = any(kind == "assist" for _, _, kind in evidence)
            # An existing descriptor or a whole candidate can also be a relay.
            # Demand actual retained proof text for the joint-construction proxy.
            prior = self.events[self.current[t]["commit"]].get("previously_published", [])
            if prior and record["fields"] == ["library"]:
                fresh = dict(aux="", proof="", libraries=[lib for lib in item.get("libraries", [])
                           if "Library_"+knowledge._digest(lib) not in prior])
                if not fragments.retention(descriptor, self.files.get(h), fresh, t,
                                           fragments.blocks(fresh))["match"]:
                    matched = None
            joint = matched in ("whole", "declarations")
            self.artifacts.append(dict(target=t, hash=h, senders=sorted(actors), structured=structured,
                version_bound=bound, joint=joint, **record,
                offers=sorted({self.events[k]["event_id"] for _, src, _ in evidence for k in src}),
                receipts=[self.events[i]["event_id"] for i, _, _ in evidence]))
            if joint:
                self.targets[t]["joint_text"] = True
                if any(kind == "file" for _, _, kind in evidence):
                    self.targets[t]["joint_file"] = True
                if structured:
                    self.targets[t]["joint_assist"] = True
                for i, prior_events, kind in evidence:
                    for k in prior_events:
                        self.edge(k, t, "delivered", "agent:"+self.events[k]["agent_id"], "file:"+h,
                                  level="L4", channel="board" if kind == "assist" else "file", grade="E1")
                self.edge(self.current[t]["commit"], t, "retained", "file:"+h, "target:"+t, level="L4",
                          grade="E3", match=matched, structured=structured)

    def run(self):
        self.timeline()
        self.decisions_and_reuse()
        self.integrate()
        repeats = defaultdict(set)
        for row in self.edges:
            if row["relation"] == "explored" and row["request"] and row["actor"]:
                repeats[row["target"], row["context"], row["request"]].add(row["actor"])
        self.stats["same_probe_multiple_roles"] = sum(len(actors) > 1 for actors in repeats.values())
        for t, g in self.targets.items():
            submit = self.submitter(t)
            g["submitter"] = submit.get("agent_id")
            if g["accepted"]:
                g["accepted_s"] = self.clock(self.events[self.current[t]["commit"]])
                self.agents[g["submitter"] or "unknown"]["accepted"] += 1
            g["first_probe_to_accepted_s"] = delta(g["first_probe_s"], g["accepted_s"])
            actor = g["submitter"] or g["owner"]
            starts = self.by_role[t, actor]
            first = min((x["seq"] for x in [*g["levels"].values(), *g["channels"].values()]),
                      default=len(self.events))
            if starts and actor and min(starts) < first and (not g["accepted"] or self.before(t, min(starts))):
                self.edge(min(starts), t, "solo_observed", "agent:"+actor, "target:"+t, level="L1")
            g["groups"] = sorted(k for k, group in self.groups.items() if t in group)
        cross = [r for r in self.requests if r["cross_role"]]
        for key in ("retrievals", "retrievals_with_bytes", "retained_files", "provider_read"):
            self.stats.setdefault(key, 0)
        self.stats.update(requests=len(self.requests), cross_role_requests=len(cross),
            unknown_provider_owner=sum(not r["owner"] for r in self.requests),
            views=sum("view" in r for r in cross), fulfilled=sum("fulfilled" in r for r in cross),
            fulfilled_after_view=sum("view" in r and "fulfilled" in r and
                self.positions[r["view"]] < self.positions[r["fulfilled"]] for r in cross),
            already_working=sum(bool(r.get("work_before_request")) for r in cross),
            request_imports=sum(r["direct"] for r in cross),
            decisions=len(self.decisions), version_bound_imports=sum(d["version_bound_import"] for d in self.decisions),
            cross_role_imports=len(self.flow),
            named_helper_edges=sum(bool(f["helper_names"]) for f in self.flow),
            named_helper_edges_after_library=sum(bool(f["helper_library_reads"]) for f in self.flow),
            named_imports=sum(bool(f["names"]) for f in self.flow),
            named_after_read=sum(bool(f["matching_reads"]) for f in self.flow),
            delivered_files=len(self.artifacts), retained_files=sum(f["joint"] for f in self.artifacts),
            probe_wait_s=round(sum(e.get("wait_seconds", 0) for e in self.events if e["event_type"] == "probe_acquired" and e.get("agent_id") != "reconstruction"), 3),
            probe_execution_s=round(sum(e.get("seconds", 0) for e in self.events if e["event_type"] == "probe_finished" and e.get("agent_id") != "reconstruction"), 3))
        groups = {"all":self.group(self.targets)}
        for name, ids in self.groups.items():
            groups[name] = self.group(ids)
            if name == "both":
                groups["outside_both"] = self.group(self.targets.keys()-ids)
        choices = {}
        for row in self.decisions:
            totals = choices.setdefault(row["choice"], Counter())
            totals["recorded"] += 1
            totals["receipt_linked"] += int(row["grade"] == "E2")
            totals["candidate_retained"] += int(row["candidate_retained"])
            totals["version_bound_import"] += int(row["version_bound_import"])
        access = AccessHistory(self)
        access_summary = access.run()
        return dict(summary=dict(schema=2, provenance=self.provenance, events=len(self.events), counts=self.stats,
                                 knowledge_access=access_summary,
                                 choices=choices,
                                 groups=groups, agents=dict(self.agents)),
                    edges=sorted(self.edges, key=lambda x:x["seq"]),
                    targets=[self.targets[t] for t in sorted(self.targets)],
                    dependencies=self.requests, artifacts=self.artifacts, flow=self.flow, decisions=self.decisions,
                    accesses=access.records, knowledge_paths=access.paths)

    def group(self, ids):
        rows = [self.targets[t] for t in ids]
        accepted = [g for g in rows if g["accepted"]]
        times = [g["first_probe_to_accepted_s"] for g in accepted if g["first_probe_to_accepted_s"] is not None]
        # Overlap is explicit. Each channel has its own evidence threshold.
        markers = {"board":"coordinated_import", "library":"named_after_library",
                 "message":"message_before_submission", "file":"joint_file"}
        combinations = Counter("+".join(ch for ch, key in markers.items() if g.get(key)) or "unobserved"
                             for g in accepted)
        return dict(targets=len(rows), accepted=len(accepted), channel_combinations=combinations,
                    levels={k:sum(k in g["levels"] for g in rows) for k in ("L1", "L2", "L3", "L4")},
                    accepted_levels={k:sum(k in g["levels"] for g in accepted) for k in ("L1", "L2", "L3", "L4")},
                    **{k:sum(bool(g.get(k)) for g in accepted) for k in
                      ("coordinated_import", "cross_role_import", "named_import", "named_after_read",
                       "named_after_library", "named_helper", "named_helper_after_library",
                       "message_before_submission", "joint_text", "joint_file", "joint_assist")},
                    timed=len(times), median_first_probe_to_accepted_s=round(median(times), 3) if times else None)
