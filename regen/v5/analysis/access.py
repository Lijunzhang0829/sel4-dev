"""Reconstruct knowledge access in append order, without granting proof credit."""
from collections import Counter, defaultdict
import json
import re

from ..knowledge import _digest
from ..work.usage_examples import declaration_records
from .archive import sha


def name_id(name):
    return sha(name.encode()) if name else None


def identity(event):
    # A role can be retired or a fresh thread can take over an existing role.
    if event.get("thread_id") and event.get("agent_id"):
        return event.get("campaign_id"), event["thread_id"], event["agent_id"]


def relative_scope(targets, consumer):
    if not targets:
        return "unbound"
    if len(targets) != 1:
        return "multi_target"
    return "same_target" if targets[0] == consumer else "cross_target"


def inputs(event, meta):
    """A decision mentions a name even if no corresponding search was recorded."""
    if event["event_type"] == "helper_decision" and event.get("name"):
        yield name_id(event["name"])
    yield from meta.get("input_names", ())


def lookup_items(event):
    for hit in event["hits"]:
        intent = hit.get("query_intent")
        n = hit.get("name")
        if not intent:
            # Old logs store only the digest. A different digest does not
            # establish that the user didn't include the name in a longer query.
            literal = n and event.get("query_hash") == name_id(n)
            intent = "known_name" if literal or event.get("ranking") == "fact" else "unknown"
        yield dict(provider=hit["id"], version=hit.get("version"), state=hit.get("state"),
                   name_hash=name_id(n), hit=hit.get("hit_id"), intent=intent,
                   origin=hit.get("origin", "generated"), scope_hash=hit.get("scope_hash"))


class AccessHistory:
    """One record per operation. Item-level exposures point to the original event."""

    def __init__(self, model):
        self.model = model
        self.records = []
        self.paths = []
        self.observations = defaultdict(list)
        self.seen = {}
        self.routes = Counter()
        self.queries = Counter()
        self.offers = defaultdict(list)
        self.shares = {}
        self.completed = {}
        self.catalog = {}
        for p, item in model.selected.items():
            self.catalog[p, _digest(item, "\n")] = declaration_records(item["aux"])
            for lib in item.get("libraries", []):
                version = _digest(lib)
                key = ("Library_"+version, version)
                if key not in self.catalog:
                    self.catalog[key] = declaration_records(lib["aux"])

    def history(self):
        for i, e in enumerate(self.model.events):
            who = identity(e)
            meta = e.get("access", {})
            if meta and meta.get("schema") != 1:
                raise ValueError("Unsupported knowledge access schema")
            route, items = self.event(e, meta)
            if route:
                if meta and meta["route"] != route:
                    raise ValueError("Conflicting access route")
                self.routes[route] += 1
                row = dict(seq=i, event=e["event_id"], route=route, targets=e.get("target_ids") or [],
                           thread=e.get("thread_id"), actor=e.get("agent_id"), attempt=e.get("attempt_id"),
                           legacy=not meta, items=items)
                self.records.append(row)
                for item in items:
                    n = item.get("name_hash")
                    prior = self.seen.get((who, n)) if who and n else None
                    if prior:
                        item["earlier_name_event"] = prior
                    if route == "find":
                        if item["intent"] == "known_name":
                            category = "known_name"
                        elif item["intent"] != "search" or not who or not n:
                            category = "unknown"
                        else:
                            category = "previously_seen" if prior else "first_observed_search"
                        item["classification"] = category
                        self.queries[category] += 1
                    if who and n:
                        self.observations[who, n].append((row, item))
                # A single response can contain several homonyms. Do not
                # impose an artificial temporal order within one response.
                if who:
                    for item in items:
                        if item.get("name_hash"):
                            self.seen.setdefault((who, item["name_hash"]), e["event_id"])
            if who:
                for n in inputs(e, meta):
                    self.seen.setdefault((who, n), e["event_id"])

    def event(self, e, meta):
        kind = e["event_type"]
        if kind == "retrieved":
            return "find", list(lookup_items(e))
        if kind == "worker_handoff":
            # A provider ID by itself does not reveal its auxiliary names.
            return "handoff", [dict(provider=h["id"], version=h["version"],
                                    state="selected", name_hash=name_id(h.get("name")))
                               for h in e["hints"]]
        if kind == "contract_read":
            return "show", [dict(provider=e["provider"], version=None, state="planned",
                                 name_hash=name_id(meta.get("main")))]
        if kind in ("provider_read", "library_read"):
            route = "show" if kind == "provider_read" else "get-library"
            p, version = e["provider"], e["version"]
            body = meta.get("declarations")
            if body is None:
                body = self.catalog.get((p, version), [])
            main = meta.get("main")
            if not main and not meta.get("excerpt") and route == "show" and p in self.model.contracts:
                main = self.model.contracts[p]["name"]
            items = [dict(provider=p, version=version, state="selected", **r) for r in body]
            if main or (not items and not meta.get("excerpt")):
                items.append(dict(provider=p, version=version, state="selected", name_hash=name_id(main)))
            return route, items
        if kind == "board_share":
            for p in e["target_ids"]:
                self.shares[p, e["version"]] = e
        if kind == "draft_read":
            source = self.shares.get((e["provider"], e["version"]))
            blocks = meta.get("declarations")
            if blocks is None:
                blocks = (source or {}).get("access", {}).get("declarations")
            if blocks is None:
                blocks = self.old_draft(e["version"])
            return "draft", self.fragments(blocks, source, e, provider=e["provider"], version=e["version"])
        if kind == "board_assist_complete":
            self.completed[e["assist_id"]] = e
        if kind in ("board_assist_cancel", "board_assist_stale"):
            self.completed.pop(e["assist_id"], None)
        if kind == "board_assist_integrate":
            source = self.completed.pop(e["assist_id"], None)
            if (source and source["target_ids"] == e["target_ids"]
                    and source.get("helper") == source.get("agent_id") and e.get("owner") == e.get("agent_id")
                    and source.get("statement_hash") == e.get("statement_hash")
                    and source.get("context_version") == e.get("context_version")
                    and source.get("file_hash") == e.get("file_hash")):
                return "assist", self.fragments(self.blocks(source), source, e)
        if kind == "proof_file":
            key = e["file_hash"]
            if e["action"] == "offer":
                self.offers[key].append(e)
            elif e["action"] == "read":
                sources = [s for s in self.offers[key] if s.get("agent_id") != e.get("agent_id")]
                # Preserve all matching offers, including those labelled
                # with the provider's goal instead of the recipient's goal.
                items = []
                for source in sources or [None]:
                    items.extend(self.fragments(self.blocks(e) or self.blocks(source or {}), source, e))
                return "artifact_read", items
        return None, []

    def old_draft(self, version):
        # Versions of historical drafts hash the raw text, not JSON file bytes.
        if not re.fullmatch(r"[0-9a-f]{64}", version or ""):
            return []
        path = self.model.work/"state/refine/drafts"/(version+".json")
        if not path.is_file() or path.resolve() != path:
            return []
        text = json.loads(path.read_bytes())
        if not isinstance(text, str) or sha(text.encode()) != version:
            raise ValueError("Archived draft differs from its recorded version")
        return declaration_records(text)

    def blocks(self, e):
        records = e.get("access", {}).get("declarations")
        if records is not None:
            return records
        raw = self.model.files.get(e.get("file_hash"))
        return declaration_records(raw.decode(errors="replace")) if raw else []

    @staticmethod
    def fragments(blocks, source, event, **fields):
        actor = (source or {}).get("agent_id") or (source or {}).get("worker")
        paired = bool(actor and event.get("agent_id") and actor != event["agent_id"])
        return [dict(state="draft", source=(source or {}).get("event_id"), sender=actor,
                     paired=paired, **fields, **r) for r in blocks or [{}]]

    def join(self):
        decisions = defaultdict(list)
        for d in self.model.decisions:
            if d["version_bound_import"]:
                decisions[d["target"], d["provider"], d["version"], d["name"]].append(d)
        for f in self.model.flow:
            target, p, version = f["target"], f["provider"], f["version"]
            who = identity(self.model.submitter(target))
            published = self.model.positions[f["publication"]]
            end = self.model.current[target]["submit"]
            for name in f["names"]:
                n = name_id(name)
                blocks = {b["block"] for b in self.catalog[p, version] if b["name_hash"] == n}
                traces = []
                for event, item in self.observations.get((who, n), ()):
                    if event["seq"] >= end:
                        break
                    route = event["route"]
                    before = event["seq"] < published
                    if route in ("draft", "artifact_read", "assist"):
                        if not item.get("paired") or item.get("block") not in blocks:
                            continue
                        if route == "draft" and item.get("provider") != p:
                            continue
                        evidence = dict(delivery=item["source"], block=item["block"], sender=item["sender"])
                    else:
                        if (before or item.get("provider") != p or item.get("version") != version
                                or item.get("state") != "selected" or item.get("origin", "generated") != "generated"):
                            continue
                        if item.get("block") and item["block"] not in blocks:
                            continue
                        evidence = dict(classification=item.get("classification"), hit=item.get("hit"))
                    traces.append(dict(event=event["event"], route=route, before_publication=before,
                                       scope=relative_scope(event["targets"], target), **evidence))
                ds = decisions[target, p, version, name]
                explicit = [d["event"] for d in ds if d["receipt_link"] == "cross_target"
                            and any(t["route"] == "find" and t["scope"] == "cross_target"
                                    and t["event"] == d["declared_retrieval"] for t in traces)]
                self.paths.append(dict(target=target, provider=p, version=version, name=name,
                                       helper=name in f["helper_names"], publication=f["publication"],
                                       submission=self.model.events[end]["event_id"], accepted=f["accepted"],
                                       decisions=[d["event"] for d in ds], explicit_cross_target=explicit,
                                       exposures=traces))

    def run(self):
        self.history()
        self.join()
        counts = Counter()
        goals = defaultdict(set)
        for path in self.paths:
            if not path["helper"]:
                continue
            flags = {"named"}
            if path["explicit_cross_target"]:
                flags.add("explicit_cross_target")
            for r in path["exposures"]:
                flags.update(("observed", r["route"], r["scope"]))
                if r["before_publication"]:
                    flags.add("before_publication")
                if r.get("classification"):
                    flags.add(r["classification"])
            for flag in flags:
                counts[flag] += 1
                goals[flag].add(path["target"])
        return dict(events=len(self.records), routes=self.routes, find_items=self.queries,
                    helper_bindings=counts, helper_targets={k:len(v) for k,v in goals.items()})
