"""Shared coordination data. Only native.Inventory can change proof selections."""
from collections import Counter, defaultdict
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

import assistance
import theory_graph
import knowledge_events
import proof_library
import retirement
from statements import LocalStatement, annotate_scope, named_statements, statement_body
from usage_examples import usage_examples
from native import read_file
from native import schedule, health, routing, libraries, tr, Inventory, ROOT, atomic, digest, encode, require

WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9']+")
LEMMA = re.compile(r"(?m)^\s*(?:lemma|theorem|corollary|lemmas)\s+([\w']+)")


def latest_input(path=Path("/log/usage-live.json")):
    """Optional receipt for this calling thread only. Never infer a token budget."""
    thread = os.getenv("CODEX_THREAD_ID")
    invocation = os.getenv("PM_INVOCATION")
    if not thread or not invocation:
        return None
    try:
        live = json.loads(path.read_bytes())
        if live.get("invocation_id") == invocation:
            return live.get("latest_input", {}).get(thread)
    except (OSError, ValueError, AttributeError):
        return None


def terms(text):
    return {t.lower() for t in WORD.findall(text)} - {
        "lemma", "theorem", "corres", "longrightarrow", "and", "top", "lambda", "def"}


def plan(contracts, workers, groups=None):
    """Group related targets greedily, using only names and frozen statements."""
    require(len(workers) == len(set(workers)) and all(
        re.fullmatch(r"[A-Za-z][\w-]{0,47}", w) for w in workers), "Invalid worker names")
    require(0 < len(workers) <= len(contracts), "Invalid worker count")
    if groups is not None:
        # Ownership can change later. Never promote proposed group members to imports.
        batches = [tuple(g["contract_ids"]) for g in groups]
        require(all(batches) and Counter(i for batch in batches for i in batch) ==
                Counter(c["id"] for c in contracts), "Invalid Theory plan coverage")
        while len(batches) < len(workers):
            batch = max(batches, key=len)
            batches.remove(batch)
            mid = len(batch)//2
            batches.extend([batch[:mid], batch[mid:]])
        # Keep existing domain affinity when co-locating group members.
        baseline = plan(contracts, workers)
        loads = dict.fromkeys(workers, 0)
        limit = (len(contracts) + len(workers) - 1) // len(workers)
        result = {}
        def priority(batch):
            votes = Counter(baseline[i] for i in batch)
            return -len(batch), -max(votes.values()), batch
        for index, batch in enumerate(sorted(batches, key=priority)):
            votes = Counter(baseline[i] for i in batch)
            # Avoid creating an empty role when only a few batches remain.
            vacant = [w for w in workers if not loads[w]]
            candidates = vacant if len(vacant) == len(batches) - index else workers
            worker = min(candidates, key=lambda w: (
                max(0, loads[w] + len(batch) - limit), -votes[w], loads[w]))
            loads[worker] += len(batch)
            result.update(dict.fromkeys(batch, worker))
        return result
    features = {c["id"]: terms(c["name"] + " " + c["statement"]) for c in contracts}
    freq = Counter(t for tokens in features.values() for t in tokens)
    groups = {w: Counter() for w in workers}
    loads = Counter()
    limit = (len(contracts) + len(workers) - 1) // len(workers)
    result = {}
    for index, k in enumerate(sorted(features, key=lambda i: (-len(features[i]), i))):
        def score(w):
            overlap = sum(1 / freq[t] for t in features[k] if groups[w][t])
            return overlap - loads[w] / limit * .2, -loads[w]
        owner = (workers[index] if index < len(workers) else
                 max((w for w in workers if loads[w] < limit), key=score))
        groups[owner].update(features[k])
        loads[owner] += 1
        result[k] = owner
    return result


def declarations(text):
    matches = list(LEMMA.finditer(text))
    for i, match in enumerate(matches):
        end = matches[i+1].start() if i+1 < len(matches) else len(text)
        yield match[1], text[match.start():end].strip()


class Board:
    def __init__(self, inv):
        self.inv = inv
        self.file = inv.home / "board.json"
        config = Path("/task/head-order.json")
        self.head = json.loads(config.read_bytes()) if config.exists() and inv.scope == "refine" else None
        self.jobs = inv.home / "jobs"
        self.jobs.mkdir(exist_ok=True)

    def read(self):
        data = json.loads(self.file.read_bytes()) if self.file.exists() else dict(
            owners={}, drafts={}, needs={}, events=[])
        # Selected entries keep their historical owner until invalidated.
        # Keep the successor even if the old role name is reused later.
        fallback = data.get("on_reopen", {})
        if fallback:
            selected = self.inv.selected()
            for k in list(fallback):
                if k not in selected:
                    data["owners"][k] = fallback.pop(k)
        if "theory_of" in data:
            self.refresh_groups(data, self.inv.selected())
        return data

    @staticmethod
    def refresh_groups(data, selected):
        edges = theory_graph.dependencies(selected, data["needs"])
        groups, _, _, conflicts = theory_graph.reconcile(data["theory_of"], edges, total=True)
        data["theory_of"] = groups
        if conflicts:
            data["theory_conflicts"] = conflicts
        else:
            data.pop("theory_conflicts", None)

    def update(self, action, worker, ids=(), *, text="", provider=None, previous=None, workers=()):
        with self.inv.lock():
            data, selected = assistance.snapshot(self)
            owners = data["owners"]
            for k in ids:
                self.inv.contract(k)
            event = dict(action=action, worker=worker, ids=list(ids), time=time.time(),
                         seq=len(data["events"])+1)
            if action == "plan":
                require(not owners, "Already planned. Use assign for transfers")
                require(len(workers) <= int(os.getenv("PM_MAX_AGENTS", str(len(workers)))), "Agent limit")
                directory = ROOT/"synthetic" if self.inv.scope == "synthetic" else Path("/task")
                path = directory/"theory-plan.json"
                groups = None
                if path.is_file():
                    raw = path.read_bytes()
                    proposal = json.loads(raw)
                    groups = proposal["theories"]
                    event.update(theory_plan_sha256=digest(raw), theory_count=len(groups))
                    data["theory_of"] = {i: g["name"] for g in groups for i in g["contract_ids"]}
                data["owners"] = plan(self.inv.spec["contracts"], workers, groups)
                data["active_workers"] = list(workers)
                event.update(workers=workers, plan_hash=tr.fingerprint(data["owners"]), scope=self.inv.scope)
            else:
                require(owners, "Run plan first")
                active = data.setdefault("active_workers", list(data["events"][0]["workers"]))
                if action in ("join", "retire"):
                    require(os.getenv("PM_AGENT", "main") == "main", "Coordinator operation")
                if action != "join":
                    require(worker in active, "Unknown worker")
                if action == "join":
                    require(re.fullmatch(r"[A-Za-z][\w-]{0,47}", worker) and worker not in active,
                            "Expected a new worker name")
                    require(len(active) < int(os.getenv("PM_MAX_AGENTS", "3")), "Agent limit")
                    active.append(worker)
                elif action == "retire":
                    require(worker != "main" and provider in active and provider != worker, "Invalid handoff")
                    transfer = [k for k,w in owners.items() if w == worker and k not in selected]
                    require(not any(set(j["targets"]).intersection(transfer) for j in self.poll([], 0)
                                    if j["state"] in ("queued","running")), "Worker has pending targets")
                    owners.update(dict.fromkeys(transfer, provider))
                    fallback = data.setdefault("on_reopen", {})
                    for k in selected:
                        if fallback.get(k, owners.get(k)) == worker:
                            fallback[k] = provider
                    active.remove(worker)
                    event.update(ids=transfer, successor=provider)
                elif action == "regroup":
                    k, = ids
                    groups = data.get("theory_of", {})
                    require(os.getenv("PM_AGENT", "main") in ("main", worker)
                            and owners[k] == worker and k not in selected, "Expected own open task")
                    require(groups.get(k) == previous and previous and previous != provider,
                            "Missing plan or group changed")
                    require(provider in groups.values() and text.strip(), "Expected live group and reason")
                    require(not any(k in j["targets"] for j in self.poll([], 0)
                                    if j["state"] in ("queued", "running")), "Pending target")
                    edges, blocked, _ = theory_graph.isolate(theory_graph.dependencies(selected, data["needs"]))
                    require(k not in blocked and all(groups.get(i) != provider for i in blocked),
                            "Resolve cyclic demand before regrouping")
                    theory_graph.validate({**groups, k: provider}, edges)
                    groups[k] = provider
                    event.update(previous=previous, planned_theory=provider, reason=text)
                elif action == "assign":
                    require(all(owners[k] == previous and k not in selected for k in ids),
                            "Owner changed or already selected")
                    event["previous"] = previous
                    owners.update(dict.fromkeys(ids, worker))
                elif action == "share":
                    k, = ids
                    require(owners[k] == worker and k not in selected, "Expected own open task")
                    require(text.strip(), "Empty draft")
                    version = digest(text.encode())
                    archive = self.inv.home / "drafts"
                    archive.mkdir(exist_ok=True)
                    atomic(archive / (version+".json"), text)
                    data["drafts"][k] = dict(version=version, seq=event["seq"], text=text)
                    event["version"] = version
                elif action == "unneed":
                    k, = ids
                    require(owners[k] == worker and k not in selected, "Expected own open task")
                    require(provider in data["needs"].get(k, {}), "No matching need")
                    del data["needs"][k][provider]
                    event.update(provider=provider)
                elif action == "need":
                    k, = ids
                    require(owners[k] == worker and k not in selected, "Expected own open task")
                    self.inv.contract(provider)
                    require(provider != k, "Self demand")
                    data["needs"].setdefault(k, {})[provider] = text
                    event.update(provider=provider, provider_owner=owners.get(provider), reason=text)
                elif action == "note":
                    event["text"] = text
                else:
                    raise ValueError("Unknown board action")
            if action in ("assign", "retire"):
                assistance.transfer(data, event)
            if "theory_of" in data:
                prior = data.get("theory_conflicts", [])
                self.refresh_groups(data, selected)
                if prior or data.get("theory_conflicts"):
                    event["theory_conflicts"] = prior + data.get("theory_conflicts", [])
            data["events"].append(event)
            atomic(self.file, data)
            trace = {k:v for k,v in event.items() if k not in ("text","reason")}
            if action == "share":
                trace["access"] = knowledge_events.body_access("share", text)
            tr.emit("board_"+action, target_ids=event["ids"], **trace)
            return event

    def tasks(self, worker=None, snapshot=None):
        data, selected = snapshot if snapshot is not None else (self.read(), self.inv.selected())
        needs = data["needs"]
        priority = defaultdict(list)
        for consumer, providers in needs.items():
            if consumer not in selected:
                for k in providers:
                    priority[k].append(consumer)
        rows = []
        for k, owner in data["owners"].items():
            if k not in selected and worker in (None, owner):
                providers = needs.get(k, {})
                rows.append(dict(id=k, name=self.inv.contract(k)["name"], owner=owner,
                                 requested_by=priority[k], waiting=sorted(providers.keys()-selected.keys()),
                                 ready=sorted(providers.keys() & selected.keys())))
                if "theory_of" in data:
                    rows[-1]["planned_theory"] = data["theory_of"][k]
        if getattr(self, "head", None) and rows:
            import head_order
            busy = {k for j in self.poll([], 0) if j["state"] in ("queued","running")
                    for k in j["targets"]}
            history = head_order.feedback(ROOT/"state/timeline.jsonl",
                                          self.inv.home/"head-feedback.json", atomic,
                                          self.head.get("explore_after",0))
            return head_order.order(rows, data, selected, busy, self.head, history)
        return sorted(rows, key=lambda x: (-len(x["requested_by"]), -len(x["ready"]), x["id"]))

    def record_order(self, op, worker, answer):
        if not getattr(self, "head", None):
            return
        if op == "handoff":
            pairs = [(worker, answer["complete"], answer.get("explore"))] if "complete" in answer else []
        else:
            rows = answer["suggested"] if op == "brief" else answer
            pairs = [(r["owner"], r["id"], r.get("explore")) for r in rows if r.get("priority")]
        if pairs:
            extra = {}
            if self.head.get("exploration"):
                visible = [answer] if op=="handoff" else rows
                extra = dict(exploration=self.head["exploration"],
                             explore_after=self.head["explore_after"],
                             explore_info={r["explore"]:r["explore_info"] for r in visible
                                           if r.get("explore_info")})
            if self.head.get("demand") or self.head.get("respond"):
                visible = [answer] if op == "handoff" else rows
                extra["plan_info"] = {r.get("complete", r.get("id")): r["plan_info"]
                                      for r in visible if "plan_info" in r}
            tr.emit("planning_recommendation", policy=self.head["policy"], interface=op,
                    recommendations=pairs, target_ids=[p[1] for p in pairs], **extra)

    def updates(self, data, selected, worker):
        # A bounded per-role cursor, separate from the board event cursor.
        path = self.inv.home/('updates-'+worker+'.json')
        with self.inv.lock():
            previous = routing.load(path)
            current = {}
            page = []
            for consumer, needs in sorted(data['needs'].items()):
                if consumer in selected or data['owners'].get(consumer)!=worker:
                    continue
                for k in sorted(needs):
                    draft = data['drafts'].get(k,{})
                    kind = 'selected' if k in selected else 'draft'
                    version = tr.fingerprint(selected[k]) if k in selected else draft.get('version')
                    if not version:
                        continue
                    key = consumer+'/'+k
                    value = [kind,version]
                    if previous.get(key)!=value:
                        if len(page)>=6:
                            continue
                        page.append(dict(consumer=consumer,provider=k,kind=kind,version=version))
                    current[key] = value
            atomic(path,current)
        if page:
            tr.emit('provider_updates',worker=worker,updates=page)
        return page

    def brief(self, worker, since):
        """Small handoff view. Declared needs are hints, never proof dependencies."""
        with self.inv.lock():
            data, selected = assistance.snapshot(self)
        require(data["owners"], "Run plan first")
        active = data.get("active_workers", data["events"][0]["workers"])
        require(worker is None or worker in active, "Unknown worker")
        tasks = self.tasks(snapshot=(data, selected))
        edges = {t["id"]: t["requested_by"] for t in tasks}
        pending = [j for j in self.poll([], 0) if j["state"] in ("running","queued")]
        busy = {k for j in pending for k in j["targets"]}
        choices = []
        for t in tasks:
            k = t["id"]
            if k in busy or (worker and t["owner"] != worker):
                continue
            seen, todo = {k}, list(edges[k])
            while todo:
                node = todo.pop()
                if node not in seen:
                    seen.add(node)
                    todo.extend(edges.get(node, []))
            choices.append(dict(id=k, owner=t["owner"], downstream=len(seen)-1,
                                waiting=t["waiting"][:5], waiting_count=len(t["waiting"]),
                                draft=k in data["drafts"]))
        if getattr(self, "head", None):
            by_id = {t["id"]: t for t in tasks}
            for choice in choices:
                row = by_id[choice["id"]]
                if row.get("priority"):
                    choice["priority"] = "complete"
                    if "plan_info" in row:
                        choice["plan_info"] = row["plan_info"]
                    if row.get("deferred_requests"):
                        choice["deferred_requests"] = row["deferred_requests"]
                    if row.get("explore") and row["explore"] not in busy:
                        choice["explore"] = row["explore"]
                        if row.get("explore_info"):
                            choice["explore_info"] = row["explore_info"]
        else:
            choices.sort(key=lambda t:(bool(t["waiting"]), -t["downstream"], not t["draft"], t["id"]))
        events = data["events"]
        require(since is None or 0 <= since <= len(events), "Invalid event cursor")
        page = events[-4:] if since is None else events[since:since+4]
        notes = []
        for e in page:
            text = e.get("text", e.get("reason",""))
            notes.append(dict(seq=e["seq"], worker=e["worker"], action=e["action"],
                              ids=e["ids"][:4], provider=e.get("provider"), preview=text[:180],
                              truncated=len(text)>180 or len(e["ids"])>4))
            if "assist_id" in e:
                notes[-1]["assist_id"] = e["assist_id"]
        cursor = page[-1]["seq"] if page else len(events)
        extra = assistance.handoff(data, worker)
        if worker and os.getenv('PM_PROVIDER_UPDATES')=='1':
            extra['updates'] = self.updates(data,selected,worker)
        return dict(**extra,caller_last_input=latest_input(), selected=len(selected), open=len(tasks), active=active[:16], active_count=len(active),
                    available=len(choices), suggested=choices[:6], pending=len(pending),
                    jobs=[dict(id=j["id"], state=j["state"], targets=j["targets"][:5],
                               waiting_for=j.get("waiting_for"))
                          for j in sorted(pending, key=lambda j:j["submitted"])[:4]],
                    events=notes, next_since=cursor, latest=len(events))

    def handoff(self, worker, target=None):
        """Keep outstanding assistance separate from current selected evidence."""
        with self.inv.lock():
            data, selected = assistance.snapshot(self)
            require(data["owners"] and worker in data.get("active_workers", data["events"][0]["workers"]),
                    "Expected an active worker")
            tasks = self.tasks(worker, (data, selected))
            pending = {k: j["id"] for j in self.poll([], 0) if j["state"] in ("queued", "running")
                       for k in j["targets"]}
        owned = [t["id"] for t in tasks]
        assists = assistance.handoff(data, worker, target)
        require(target is None or target in owned or assists, "Target is not open for this worker")
        if target:
            focus = [t for t in tasks if t["id"] == target]
        else:
            focus = [t for t in tasks if t["id"] not in pending][:4]
        keys = [t["id"] for t in focus]
        ready = list(dict.fromkeys(k for t in focus for k in t["ready"]))
        query = " ".join(self.inv.contract(k)["statement"] for k in keys)
        hits = self.find(query, snapshot=(data, selected), limit=50, verified=True) if terms(query) else []
        providers = list(dict.fromkeys(ready + [h["id"] for h in hits if "imports" not in h]))[:6]
        hints = [dict(library=h["id"], lemma=h["name"][:80], prerequisite_preview=h["imports"][:6])
                 for h in hits if "imports" in h][:4]
        packet = dict(worker=worker, board_seq=len(data["events"]), open_count=len(owned),
                      open_ids=owned[:64], more=len(owned)>64,
                      pending={k:pending[k] for k in owned[:64] if k in pending},
                      pending_count=sum(k in pending for k in owned),
                      focus=[dict(id=t["id"], waiting=t["waiting"][:5], ready=t["ready"][:6],
                                  job=pending.get(t["id"])) for t in focus],
                      providers=[dict(id=k, name=self.inv.contract(k)["name"][:80],
                                      version=digest(encode(selected[k]))) for k in providers],
                      library_hints=hints, **assists)
        if "theory_of" in data:
            for entry in packet["focus"]:
                entry["planned_theory"] = data["theory_of"][entry["id"]]
        if getattr(self, "head", None) and not target and focus and focus[0].get("priority"):
            packet["complete"] = focus[0]["id"]
            if "plan_info" in focus[0]:
                packet["plan_info"] = focus[0]["plan_info"]
            if focus[0].get("deferred_requests"):
                packet["deferred_requests"] = focus[0]["deferred_requests"]
            if focus[0].get("explore") and focus[0]["explore"] not in pending:
                packet["explore"] = focus[0]["explore"]
                if focus[0].get("explore_info"):
                    packet["explore_info"] = focus[0]["explore_info"]
        tr.emit("worker_handoff", target_ids=keys, worker=worker, board_seq=packet["board_seq"],
                packet_bytes=len(encode(packet)), packet_hash=digest(encode(packet)),
                assistance=[{k:t[k] for k in ("id","target","status","context_version")}
                            for t in assists.get("assists",[])],
                access=knowledge_events.access("handoff"),
                hints=[dict(id=p["id"], version=p["version"], name=p["name"], kind="main")
                       for p in packet["providers"]]
                      + [dict(id=h["library"], version=h["library"][8:], name=h["lemma"]) for h in hints])
        return packet

    def find(self, query, target=None, limit=6, *, snapshot=None, verified=False,
             statement=None, deps=(), library_ids=(), examples=0, exact_names=(), experiment=None):
        end = None
        if snapshot is None:
            with self.inv.lock():
                snapshot = self.read(), self.inv.selected()
                if experiment is not None:
                    end = retirement.cursor(ROOT / "state/timeline.jsonl")
        data, selected = snapshot
        require(0 <= examples <= 3, "Request at most three examples")
        local = LocalStatement(statement) if statement is not None else None
        explicit = terms(query)
        wanted = set(explicit)
        if target:
            wanted.update(terms(self.inv.contract(target)["statement"]))
        require((exact_names or local or wanted) and 0 < limit <= 50, "Provide search terms, statement or target, limit 1..50")
        hits = []
        listing = named_statements if local else declarations
        window = None
        if experiment is not None and not (exact_names or local or deps or library_ids or verified):
            window = retirement.pilot(self.inv, selected, target, experiment, end)

        def add(key, name, text, state, version, **metadata):
            if exact_names and name not in exact_names:
                return
            similarity = 0
            if local:
                head = statement_body(text)
                match, similarity = local.compare(head)
                metadata.update(statement_match=match, similarity=similarity)
            elif "imports" in metadata:
                head = text
            else:
                head = re.split(r"(?m)^\s*(?:by|apply|proof)\b", text)[0]
            title, words = terms(name), terms(head)
            score = len(wanted & words) + 3 * len(wanted & title)
            query_score = len(explicit & words) + 3 * len(explicit & title)
            if (window and state == "selected" and
                    (key not in self.inv.by_id or name != self.inv.by_id[key]["name"]) and
                    not window.admit((key, name), score, query_score)):
                return
            if not exact_names and not score and not similarity:
                return
            hits.append(dict(id=key, name=name, state=state, version=version,
                             owner=data["owners"].get(key), score=score, query_score=query_score,
                             preview=" ".join(head.split())[:220], **metadata))

        for k, c in self.inv.by_id.items():
            if k == target or (verified and k not in selected):
                continue
            item = selected.get(k)
            draft = data["drafts"].get(k)
            state = "selected" if item else "draft" if draft else "planned"
            version = digest(encode(item)) if item else draft and draft["version"]
            body = item["aux"] if item else draft["text"] if draft else ""
            add(k, c["name"], c["statement"], state, version)
            for name, text in listing(body):
                add(k, name, text, state, version)
        catalog = {key:lib for item in selected.values() for key,lib in libraries(item).items()}
        for key,lib in catalog.items():
            for name,text in listing(lib["aux"]):
                add(key, name, text, "selected", key[8:], imports=lib["imports"])

        # Preserve the combined lexical score for telemetry and as a tie-breaker.
        # Scope and accepted use sites describe results; they do not predict cost.
        hits.sort(key=lambda h: (h.get("statement_match") != "same_tokens", -h["query_score"],
                                 -h.get("similarity",0), -h["score"], h["state"]!="selected", h["id"]))
        if not exact_names:
            hits = hits[:limit]
        if exact_names or local or deps or library_ids:
            annotate_scope(self.inv, selected, catalog, hits, target, deps, library_ids)
        if examples:
            hits = usage_examples(self.inv, selected, hits, limit=examples)
        return hits

    def report(self):
        data = self.read()
        owners = data["owners"]
        selected = self.inv.selected()
        pairs = [(k, dep) for k, x in selected.items() for dep in x["imports"]]
        cross = [(k, dep) for k, dep in pairs if k in owners and dep in owners
                 and owners[k] != owners[dep]]
        timings = {}
        for log in (self.inv.log, *sorted((ROOT/"state").glob("probe*/probes.jsonl"))):
            if not log.exists():
                continue
            starts = {}
            with log.open() as f:
                for line in f:
                    if not line.endswith("\n"):
                        continue
                    row = json.loads(line)
                    if row["status"] == "running":
                        starts[row["run"]] = row
                        continue
                    op = row.get("operation", "probe")
                    if op == "generate":
                        continue
                    bucket = timings.setdefault(op, dict(results=Counter(), seconds=0))
                    bucket["results"][row["status"]] += 1
                    if op == "probe":
                        if "prefix_segments" in row:
                            for metric in ("prefix_segments", "resumed_segments", "stored_segments"):
                                bucket[metric] = bucket.get(metric, 0) + row.get(metric, 0)
                            bucket.setdefault("purposes", Counter())[row.get("probe_purpose", "unknown")] += 1
                            if row.get("ml_timeout"):
                                phase = "body" if row.get("body_started") else "prefix"
                                bucket.setdefault("timeouts", Counter())[phase] += 1
                        start = starts.get(row["run"],row)
                        bucket["seconds"] += row.get("seconds", row["time"] - start["time"])
                        bucket["queue_seconds"] = bucket.get("queue_seconds", 0) + start.get("wait_seconds", start["time"] - start["queued"])
                    else:
                        bucket["seconds"] += row["seconds"]
                        if row["status"] == "partial":
                            for metric in ("verified", "unverified"):
                                bucket[metric] = bucket.get(metric, 0) + len(row[metric])
                        for metric in ("target_seconds", "dependency_seconds"):
                            if metric in row:
                                bucket[metric] = bucket.get(metric, 0) + row[metric]
        return dict(total=len(self.inv.by_id), selected=len(selected),
                    by_current_owner=Counter(owners.get(k, "unassigned") for k in selected),
                    named_lemma_declarations=sum(len(LEMMA.findall(x["aux"])) for x in selected.values()),
                    direct_imports=len(pairs), cross_owner_imports=len(cross),
                    cross_owner_consumers=len({k for k, _ in cross}),
                    open_tasks_with_requests=sum(bool(t["requested_by"]) for t in self.tasks()),
                    jobs=Counter(j["state"] for j in self.poll([], 0)), timings=timings,
                    built_link=self.inv.built.is_symlink(), independent_audit="pending")

    def advise(self):
        """Return bounded options. Only the coordinator can act on the advice."""
        require(os.getenv("PM_ARM", "proofmason") == "proofmason", "Advice disabled for baseline")
        with self.inv.lock():
            data, selected = assistance.snapshot(self)
        tasks = self.tasks(snapshot=(data, selected))
        jobs = self.poll([], 0)
        pending = [j for j in jobs if j["state"] in ("running","queued")]
        backlog = [j for j in pending if j["state"]=="queued" and not j.get("attempts")]
        oldest = max([0] + [int(time.time()-j["submitted"]) for j in backlog])
        advice = []
        if oldest >= 60 or len(backlog) >= 3:
            advice.append("group_shared_imports")
            if os.getenv("PM_CHECKER_POLICY") != "fixed-cold" and not (self.inv.home/"service.json").exists():
                advice.append("consider_resident")
        busy = {k for j in pending for k in j["targets"]}
        demand = sorted((t for t in tasks if t["requested_by"]),
                        key=lambda t:-len(t["requested_by"]))
        if demand:
            advice.append("prioritize_requested_providers")
        if any(len(t["requested_by"]) >= 2 for t in demand):
            advice.append("consider_shared_draft")
        workers = set(data.get("active_workers", data["owners"].values()))
        assists = assistance.tasks(data)
        helpers = {t["helper"] for t in assists if t["status"] in assistance.WORKING}
        idle = sorted(workers - {t["owner"] for t in tasks} - helpers)
        # These are board responsibilities. A worker can own a waiting target
        # and simultaneously make progress on someone else's subgoal.
        roles = {w:set() for w in sorted(workers)}
        for t in tasks:
            if t["owner"] in roles:
                roles[t["owner"]].add("owning")
                if t["waiting"] or t["id"] in busy:
                    roles[t["owner"]].add("waiting")
        for worker in helpers & workers:
            roles[worker].add("assisting")
        if any(t["status"] == "completed" for t in assists):
            advice.append("review_assistance")
        if idle and tasks:
            advice.append("consider_assistance")
        transfer = [t["id"] for t in tasks if not t["waiting"] and t["id"] not in busy] if idle else []
        # Advisory only. Explicit assign/retire still transfer open subgoals.
        transfer, joint = assistance.transfer_advice(transfer, assists)
        if transfer:
            advice.append("consider_transfer")
        pool = routing.pool(self.inv.home)
        if pool["can_probe"] and pool["busy_probes"] and pool["busy_probes"]==pool["probes"]:
            advice.append("consider_probe_lane")
        if len(pending)>1 and pool["can_resident"] and os.getenv("PM_CHECKER_POLICY")!="fixed-cold":
            advice.append("consider_resident_lane")
        if not pool["free"] and pending and not pool["residents"]:
            advice.append("release_idle_probe_for_formal_check")
        report = dict(options=advice, pool=pool, queued=len(backlog), oldest_s=oldest,
                      providers=[t["id"] for t in demand[:5]], idle=idle,
                      worker_activity={w:sorted(v) or ["available"] for w,v in roles.items()},
                      transferable=transfer[:5], open_tasks=len(tasks))
        if joint:
            report["joint_targets"] = joint
        if assists:
            report.update(assist_count=len(assists), assists=[
                {k: t[k] for k in ("id", "owner", "helper", "target", "status")} for t in assists[:5]])
        if os.getenv('PM_PROVIDER_UPDATES')=='1':
            report['handoff'] = [dict(id=k,owner=data['owners'][k],inflight=k in busy,
                draft_chars=len(data['drafts'].get(k,{}).get('text','')))
                for k in (transfer+sorted(busy))[:5] if k in data['owners']]
        if os.getenv('PM_REUSE_ADVICE')=='1':
            report.update(self.reuse_advice())
        tr.emit("management_advice", **report)
        return report

    def reuse_advice(self):
        selected = self.inv.selected()
        groups = defaultdict(set)
        for k,item in selected.items():
            context = [self.inv.contract(k)['context'], item['imports'],item.get('libraries',[])]
            for name,body in declarations(item['aux']):
                groups[name,tr.fingerprint([context,body])].add(k)
        shared = [dict(name=name,signature=sig,consumers=sorted(users)[:6])
                  for (name,sig),users in groups.items() if len(users)>1]
        costs = Counter()
        versions = routing.versions(self.inv.sources(selected,sorted(selected))[1],selected) if selected else {}
        for row in routing.load(self.inv.home/'reload-observations.json').get('recent',[]):
            for root in row['roots']:
                if root in selected and row['requested'].get(root)==versions.get(root):
                    costs[root] += sum(row['seconds'].get(k,0) for k in row['loaded'])
        prune = []
        for root,total in costs.most_common(5):
            if total<=0 or not selected[root]['imports']:
                continue
            affected = {root}
            while True:
                more = {k for k,item in selected.items() if affected.intersection(item['imports'])}-affected
                if not more:
                    break
                affected.update(more)
            prune.append(dict(target=root,reload_s=total,recheck_count=len(affected)))
        return dict(library_candidates=shared[:5],minimize_candidates=prune)

    def submit(self, targets, timeout, resident, auto=False, partial=False):
        requested_route = 'resident' if resident else 'auto' if auto else 'cold'
        if os.getenv('PM_CONTROLLED_ROUTE') == 'auto-v4' and os.getenv('PM_CHECKER_POLICY') == 'choice':
            resident, auto = False, True
        require(not resident or os.getenv("PM_CHECKER_POLICY") != "fixed-cold", "Cold checks only")
        require(isinstance(targets, dict) and targets and timeout > 0, "Expected batch and timeout")
        for k in targets:
            self.inv.contract(k)
        entries = self.inv.selected()
        entries.update(targets)
        _, closure = self.inv.sources(entries, sorted(targets))
        job = digest(encode([self.inv.spec["benchmark_id"], targets, timeout, resident, uuid.uuid4().hex]))
        path = self.jobs / (job + ".json")
        actor = tr.identity()
        attempt = actor["attempt_id"] or job
        tr.emit("job_submitted", job_id=job, attempt_id=attempt, target_ids=sorted(targets),
                candidate=digest(encode(targets)), resident=resident, auto=auto, requested_route=requested_route,
                allow_partial=partial, owner_at_submit=tr.owners(self.inv.home,targets))
        atomic(path, dict(id=job, closure_count=len(closure), submitter=actor, attempt_id=attempt, state="queued", inputs=targets, submitted=time.time(),
                          timeout=timeout, resident=resident, auto=auto, allow_partial=partial))
        return job

    def queue(self):
        paths = sorted(self.jobs.glob('*.json'),key=lambda p:p.stat().st_mtime_ns)
        if os.getenv('PM_ORDER_BY_CONTEXT')!='1':
            return paths
        selected = self.inv.selected()
        needs = self.read()['needs']
        demand = Counter(k for c,ps in needs.items() if c not in selected for k in ps)
        caches = [routing.load(d/'cost.json').get('versions',{}) for _,_,d in routing.residents(self.inv.home)]
        now = time.time()
        def priority(pair):
            path,job = pair
            age = now-job['submitted']
            if age>=300 or schedule.remaining()<60:
                return (0,job['submitted'])
            entries = {**selected,**job['inputs']}
            try:
                order = self.inv.dependency_order(entries,sorted(job['inputs']))
                versions = routing.versions(order,entries)
            except (KeyError,ValueError):
                return (2,job['submitted'])
            hits = max((sum(cache.get(k)==versions[k] for k in order if k not in job['inputs'])
                        for cache in caches),default=0)
            return (1,-age-2*hits-10*sum(demand[k] for k in job['inputs']))
        jobs = [(p,routing.load(p)) for p in paths]
        return [p for p,j in sorted((pair for pair in jobs if pair[1].get('state') in ('queued','running')),
                                    key=priority)]

    def run_one(self):
        # Per-job locks are released on process death. An interrupted job is
        # rechecked from immutable inputs. Accept is idempotent for identical bytes.
        for path in self.queue():
            with path.with_suffix(".lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                job = json.loads(path.read_bytes())
                if job["state"] not in ("queued", "running"):
                    continue
                if health.paused():
                    return None
                blocked = schedule.blocked(self.inv.home,job)
                if blocked:
                    if blocked != job.get("waiting_for"):
                        # A blocked queue scan is not an execution or a proof attempt.
                        job.update(waiting_for=blocked, retry_at=time.time()+30)
                        atomic(path,job)
                        tr.emit("job_preflight_wait", job_id=job["id"], target_ids=sorted(job["inputs"]),
                                reason=blocked, retry_at=job["retry_at"])
                    continue
                if (time.time() < job.get("retry_at", 0) and
                        not schedule.claim_ticket(self.inv.home,job)):
                    continue
                if job["state"] == "running":
                    tr.emit("job_abandoned", job_id=job["id"], execution_id=job.get("execution_id"))
                execution = uuid.uuid4().hex
                job.pop("run", None)
                job.pop("waiting_for", None)
                job["claims"] = job.get("claims", job.get("attempts",0))+1
                job.update(execution_id=execution, state="running", started=time.time(), attempts=job.get("attempts", 0)+1)
                atomic(path, job)
                fields = dict(job_id=job["id"], execution_id=execution,
                              attempt_id=job.get("attempt_id", job["id"]),
                              target_ids=sorted(job["inputs"]), submitter=job.get("submitter"))
                tr.emit("job_claimed", **fields, number=job["attempts"],
                        age_s=job["started"]-job["submitted"],
                        first_claim=job["claims"] == 1,
                        queue_wait_s=(job["started"]-job["submitted"] if job["claims"] == 1 else None),
                        retry_wait_s=(max(0, job["started"]-job["retry_at"]) if "retry_at" in job else None))
                env = dict(os.environ, PM_JOB=job["id"], PM_EXECUTION=execution,
                           PM_ATTEMPT=fields["attempt_id"])
                cmd = [sys.executable, str(ROOT / "native.py")]
                if self.inv.scope == "synthetic":
                    cmd.append("--synthetic")
                check = cmd + ["check-batch", "-", "--timeout", str(job["timeout"])]
                if job.get("allow_partial"):
                    check.append("--partial")
                if job["resident"]:
                    check.append("--resident")
                elif job.get("auto"):
                    check.append("--auto")
                tr.emit("job_started", **fields, resident=job["resident"])
                result = subprocess.run(check, env=env, input=encode(job["inputs"]), capture_output=True)
                run = result.stdout.decode(errors="replace").partition(" ")[0]
                if re.fullmatch("[a-f0-9]{32}", run):
                    job["run"] = run
                tr.emit("job_checked", **fields, native_run_id=job.get("run"), returncode=result.returncode)
                receipt = self.inv.runs/run/"result.json" if "run" in job else None
                checked = json.loads(receipt.read_bytes()) if receipt and receipt.exists() else {}
                if result.returncode and 'run' not in job and health.paused():
                    job.update(state='queued',attempts=job['attempts']-1)
                    atomic(path,job)
                    tr.emit('job_deferred',**fields,reason='model_paused')
                    return job['id']
                if result.returncode and "run" in job:
                    failure = checked.get("infrastructure_error")
                    if failure == "capacity_wait" or (failure == "memory_pressure" and checked.get("returncode") == 75):
                        # No proof ran. Keep the original candidate queued, with a
                        # distinct admission counter and bounded backoff.
                        waits = job.get("admission_waits",0)+1
                        job.update(state="queued", attempts=job["attempts"]-1,
                                   waiting_for=checked.get("wait_reason","native_capacity"), admission_waits=waits,
                                   retry_at=time.time()+min(30,2**min(waits,5)))
                        if job["waiting_for"] == "build":
                            job["retry_at"] = time.time()+30
                        elif job["waiting_for"] in ("resident_queue", "resident_startup"):
                            # The ready/release ticket normally wakes one compatible job.
                            job["retry_at"] = time.time()+15
                        atomic(path,job)
                        tr.emit("job_deferred", **fields, native_run_id=run,
                                reason=job["waiting_for"], retry_at=job["retry_at"])
                        return job["id"]
                    if failure and job["attempts"] < 3:
                        job.setdefault("retries", []).append(dict(run=run, error=failure, execution=execution))
                        job.update(state="queued", retry_at=time.time()+2**job["attempts"])
                        atomic(path, job)
                        tr.emit("job_retry", **fields, native_run_id=run, reason=failure, retry_at=job["retry_at"])
                        return job["id"]
                partial = (result.returncode == 3 and job.get("allow_partial", False)
                           and checked.get("status") == "partial")
                if (not result.returncode or partial) and "run" in job:
                    diagnostic = result.stderr
                    result = subprocess.run(cmd + ["accept", run] + (["--partial"] if partial else []),
                                            capture_output=True, env=env)
                    if result.returncode:
                        job["state"] = "conflict"
                    elif partial:
                        job.update(state="partial", verified=checked["verified"], unverified=checked["unverified"])
                        result.stderr = diagnostic
                    else:
                        job["state"] = "accepted"
                else:
                    job["state"] = "failed"
                job.update(finished=time.time(), diagnostic=result.stderr.decode(errors="replace")[-1500:])
                atomic(path, job)
                if not schedule.admitted(self.inv.home):
                    schedule.notify(self.inv.home,'build')
                tr.emit("job_finished", **fields, native_run_id=job.get("run"), status=job["state"],
                        verified=job.get("verified"), unverified=job.get("unverified"))
                return job["id"]
        return None

    def poll(self, ids, wait):
        require(all(re.fullmatch("[0-9a-f]{64}", k) for k in ids), "Bad job ID")
        until = time.monotonic() + wait
        while True:
            paths = [self.jobs / (k+".json") for k in ids] if ids else sorted(self.jobs.glob("*.json"))
            jobs = [json.loads(p.read_bytes()) for p in paths]
            if any(j["state"] not in ("queued", "running") for j in jobs) or time.monotonic() >= until:
                return [dict({k:v for k,v in j.items() if k != "inputs"}, targets=list(j["inputs"])) for j in jobs]
            time.sleep(.2)

def minimize(board, args):
    """Try removals one at a time. Never edit selected inputs or issue credit."""
    inv = board.inv
    entries = inv.selected()
    inv.contract(args.id)
    require(args.id in entries and args.limit > 0 and args.timeout > 0,"Need a selected goal and positive limits")
    original = entries[args.id]
    candidate = original
    required = {d for lib in libraries(candidate).values() for d in lib["imports"]}
    removable = set(candidate["imports"])-required
    def reduction(dep):
        trial = dict(candidate,imports=[k for k in candidate["imports"] if k!=dep])
        return len(inv.sources({**entries,args.id:trial},[args.id])[1])
    trials = []
    passed = None
    cmd = [sys.executable,str(ROOT/"native.py")]
    if inv.scope=="synthetic":
        cmd.append("--synthetic")
    for dep in sorted(removable,key=lambda d:(reduction(d),d))[:args.limit]:
        require(inv.selected()==entries, "Selection changed during minimization")
        trial = dict(candidate,imports=[k for k in candidate["imports"] if k!=dep])
        result = subprocess.run(cmd+["check-batch","-","--timeout",str(args.timeout),"--auto"],
                                input=encode({args.id:trial}),capture_output=True)
        rid = result.stdout.decode(errors="replace").partition(" ")[0]
        require(re.fullmatch("[a-f0-9]{32}",rid), "Trial did not issue a receipt")
        receipt = json.loads((inv.runs/rid/"result.json").read_bytes())
        status = receipt["status"]
        trials.append(dict(removed=dep,run=rid,status=status))
        tr.emit("import_trial",target_ids=[args.id],provider=dep,native_run_id=rid,status=status)
        if not result.returncode and status=="passed":
            passed,candidate = rid,trial
        elif status!="failed":
            break
    require(inv.selected()==entries, "Selection changed during minimization")
    return dict(id=args.id,original=original["imports"],proposed=candidate["imports"],
                          trials=trials,checked_run=passed,selected_unchanged=True)


def artifact(board, args):
    """Fingerprint an explicitly offered/read file, optionally checking a batch embedding."""
    board.inv.contract(args.target)

    def read(path):
        path = path.resolve(strict=True)
        require(ROOT.resolve() in path.parents and path.is_file(), "Expected a file in /work")
        return path.read_bytes()

    data = read(args.file)
    require(data.strip(), "Empty artifact")
    version = None
    if args.batch:
        batch = json.loads(read(args.batch))
        require(isinstance(batch, dict) and isinstance(batch.get(args.target), dict), "Expected a target-keyed batch")
        item = batch[args.target]
        text = data.decode().strip()
        fields = [item["proof"], item["aux"]] + [lib["aux"] for lib in item.get("libraries", [])]
        require(any(text in field for field in fields), "Fragment missing from target")
        version = tr.fingerprint(item)
    elif args.candidate:
        batch = json.loads(data)
        require(isinstance(batch, dict), "Expected a target-keyed batch")
        version = tr.fingerprint(batch[args.target])
    access = knowledge_events.body_access("artifact_"+args.mode,
                                          "" if args.candidate else data.decode(errors="replace"))
    return tr.emit("proof_file", target_ids=[args.target], action=args.mode, access=access,
                   file_hash=digest(data), file_bytes=len(data), candidate_version=version,
                   declaration_hashes=[d["block"] for d in access["declarations"]],
                   match="fragment" if args.batch else "candidate" if args.candidate else "unbound")


def exchange(board, args):
    board.inv.contract(args.target)
    actor = os.getenv("PM_AGENT")
    require(actor and actor != args.peer and re.fullmatch(r"[A-Za-z][\w-]{0,47}", args.peer),
            "Set PM_AGENT and identify a different peer")
    require((args.mode == "receive") == bool(args.ref), "Only receive requires --ref")
    ref = args.ref or uuid.uuid4().hex
    require(re.fullmatch("[0-9a-f]{32}", ref), "Use the sender's exchange ID")
    tr.emit("peer_exchange", target_ids=[args.target], action=args.mode,
            peer=args.peer, reference_hash=digest(ref.encode()))
    return ref


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic", action="store_true")
    sub = parser.add_subparsers(dest="action", required=True)
    assistance.parser(sub)
    p = sub.add_parser("exchange")
    p.add_argument("mode", choices=["send", "receive"])
    p.add_argument("target")
    p.add_argument("peer")
    p.add_argument("--ref")
    p = sub.add_parser("artifact")
    p.add_argument("mode", choices=["offer", "read"])
    p.add_argument("target")
    p.add_argument("file", type=Path)
    group = p.add_mutually_exclusive_group()
    group.add_argument("--candidate", action="store_true")
    group.add_argument("--batch", type=Path)
    p = sub.add_parser("get-library")
    p.add_argument("name")
    p.add_argument("--target")
    prune = sub.add_parser("minimize")
    prune.add_argument("id")
    prune.add_argument("--limit",type=int,default=3)
    prune.add_argument("--timeout",type=int,default=300)
    p = sub.add_parser("handoff")
    p.add_argument("worker")
    p.add_argument("--target")
    p = sub.add_parser("brief")
    p.add_argument("worker", nargs="?")
    p.add_argument("--since", type=int)
    sub.add_parser("join").add_argument("worker")
    p = sub.add_parser("retire")
    p.add_argument("worker")
    p.add_argument("--to", dest="provider", default="main")
    p = sub.add_parser("unneed")
    p.add_argument("worker")
    p.add_argument("ids", nargs=1)
    p.add_argument("provider")
    sub.add_parser("pool")
    sub.add_parser("report")
    sub.add_parser("advise")
    sub.add_parser("plan").add_argument("workers", nargs="+")
    sub.add_parser("tasks").add_argument("worker", nargs="?")
    sub.add_parser("events").add_argument("--since", type=int, default=0)
    p = sub.add_parser("regroup")
    p.add_argument("worker")
    p.add_argument("ids", nargs=1)
    p.add_argument("provider", metavar="GROUP")
    p.add_argument("--from", dest="previous", required=True)
    p.add_argument("--reason", dest="text", required=True)
    for op in ("share", "need", "assign", "note"):
        p = sub.add_parser(op)
        p.add_argument("worker")
        if op != "note":
            p.add_argument("ids", nargs="+" if op == "assign" else 1)
        if op == "share":
            p.add_argument("file", type=Path)
        elif op == "assign":
            p.add_argument("--from", dest="previous", required=True)
        else:
            if op == "need":
                p.add_argument("provider")
            p.add_argument("text")
    p = sub.add_parser("find")
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--receipt", action="store_true",
                   help="Wrap the usual answer as {retrieval_id,result} for later decision attribution")
    p.add_argument("--target")
    p.add_argument("--limit", type=int, help="Hard result limit (default 6, plus up to 2 base previews for mixed lexical search)")
    p.add_argument("--statement", metavar="FILE", help="One local lemma or proposition, '-' for stdin")
    proof_library.arguments(p)
    p.add_argument("--dep", action="append", default=[], help="Proposed direct import (selected target)")
    p.add_argument("--library", action="append", default=[], help="Proposed selected Library_HASH")
    p.add_argument("--examples", nargs="?", type=int, choices=[1,2,3], const=1, default=0,
                   help="Show accepted syntactic use sites per hit (default when requested: 1)")
    p = sub.add_parser("decision")
    p.add_argument("target")
    p.add_argument("provider")
    p.add_argument("choice", choices=["import","template","local","reject","draft"])
    p.add_argument("--name")
    p.add_argument("--source", action="append", choices=[
        "board_exchange", "library_retrieval", "direct_message", "shared_file", "local_context", "isabelle_query"])
    p.add_argument("--ref", action="append", help="Message, file, board or query reference (repeatable)")
    p.add_argument("--hit", help="Proof Library hit_id")
    p.add_argument("--from-target", help="Original target of a selected generated find --receipt")
    p.add_argument("--retrieval", help="Exact find --receipt retrieval_id, including earlier attempts")
    p.add_argument("--version")
    p.add_argument("--reason", choices=["simple","context","available","pending","mismatch","unknown"], default="unknown")
    p = sub.add_parser("draft")
    p.add_argument("id")
    p.add_argument("version")
    p.add_argument("--target")
    p = sub.add_parser("submit")
    p.add_argument("--partial", action="store_true", help="select verified targets even if siblings fail")
    p.add_argument("file", type=Path)
    p.add_argument("--timeout", type=int, default=4500)
    route = p.add_mutually_exclusive_group()
    route.add_argument("--resident", action="store_true")
    route.add_argument("--auto", action="store_true")
    p = sub.add_parser("worker")
    p.add_argument("--once", action="store_true")
    p.add_argument("--floor-gib", type=float, default=15)
    p = sub.add_parser("poll")
    p.add_argument("ids", nargs="*")
    p.add_argument("--wait", type=float, default=0)
    a = parser.parse_args()
    board = Board(Inventory(a.synthetic))
    op = a.action
    if op == "assist":
        answer = assistance.run(board, a)
    elif op == "exchange":
        answer = exchange(board, a)
    elif op == "artifact":
        answer = artifact(board, a)
    elif op == "minimize":
        answer = minimize(board,a)
    elif op == "pool":
        answer = routing.pool(board.inv.home)
    elif op == "get-library":
        catalog = {key:lib for item in board.inv.selected().values() for key,lib in libraries(item).items()}
        answer = catalog[a.name]
        if a.target:
            board.inv.contract(a.target)
        tr.emit("library_read", target_ids=[a.target] if a.target else [],
                provider=a.name, version=a.name[8:], output_bytes=len(encode(answer)),
                access=knowledge_events.body_access("get-library", answer["aux"]))
    elif op == "advise":
        answer = board.advise()
    elif op == "report":
        answer = board.report()
    elif op == "handoff":
        answer = board.handoff(a.worker, a.target)
        board.record_order(op, a.worker, answer)
    elif op == "brief":
        answer = board.brief(a.worker, a.since)
        board.record_order(op, a.worker, answer)
    elif op == "tasks":
        answer = board.tasks(a.worker)
        board.record_order(op, a.worker, answer)
    elif op == "events":
        answer = board.read()["events"][a.since:]
    elif op == "find":
        start = time.monotonic()
        statement = read_file(a.statement) if a.statement is not None else None
        experiment = {}
        answer, hits, mode, observations = proof_library.find(board, a, statement, terms, experiment)
        trace = []
        for h in hits:
            h["hit_id"] = tr.fingerprint([h["id"], h["name"], h["version"], h.get("scope_hash"),
                                          h.get("probe_id")])
            hit = {k:h[k] for k in ("id","name","version","state","score","query_score",
                                    "statement_match","similarity","scope","kind","origin","backend",
                                    "scope_hash","probe_id","hit_id","canonical","reason",
                                    "namespace_ambiguous") if k in h}
            if "examples" in h:
                hit["examples"] = [{k:v for k,v in ex.items() if k in
                                    ("consumer","version","relation","field","line","evidence")}
                                   for ex in h["examples"]]
            trace.append(hit)
        # pmtrace assigns a 32-character UUID at append time. Account for
        # the envelope in output sizes without changing the legacy JSON.
        if a.receipt:
            answer = dict(retrieval_id="0"*32, result=answer)
        output_bytes = len(json.dumps(answer, ensure_ascii=False).encode())
        with (board.inv.home / "retrieval.jsonl").open("a") as log:
            print(json.dumps(dict(time=time.time(), seconds=time.monotonic()-start,
                                  target=a.target, hits=[h["id"] for h in hits],
                                  output_bytes=output_bytes)), file=log)
        query_hash = (digest(a.query.encode()) if mode in ("query_first","local_statement")
                      else tr.fingerprint([a.query,a.fact,a.pattern,a.term]))
        access = knowledge_events.search_access(a, statement, mode, trace)
        event_id = tr.emit("retrieved", target_ids=[a.target] if a.target else [], query_hash=query_hash,
                           access=access,
                           hits=trace, ranking=mode, observations=observations, origin_filter=a.origin,
                           statement_hash=digest(statement.encode()) if statement is not None else None,
                           dependencies=a.dep, library_ids=a.library, example_limit=a.examples,
                           receipt=a.receipt, limit=a.limit, output_bytes=output_bytes,
                           elapsed_ms=round((time.monotonic()-start)*1000, 3), **experiment)
        if a.receipt:
            knowledge_events.save_receipt(board.inv.home, event_id, a.target, trace)
            answer["retrieval_id"] = event_id
    elif op == "decision":
        board.inv.contract(a.target)
        if a.from_target is not None:
            board.inv.contract(a.from_target)
            require(a.retrieval and a.provider != "-" and a.choice != "draft",
                    "Use --from-target only with a selected provider and --retrieval")
        if a.source or a.hit:
            require(os.getenv("PM_ATTEMPT", "").strip(), "Set PM_ATTEMPT for the candidate and submission")
        if a.hit:
            require(re.fullmatch("[0-9a-f]{64}", a.hit) and a.name, "Use --hit HIT_ID with --name NAME")
        if a.retrieval is not None:
            require(a.hit, "Use --retrieval with --hit HIT_ID and --name NAME")
        selected = board.inv.selected()
        version = a.version
        if a.provider == "-":
            require(a.choice in ("local", "template", "reject"), "Import or draft requires a provider")
        elif a.provider.startswith("Library_"):
            require(any(a.provider in libraries(v) for v in selected.values()), "Unknown library")
            require(not version or version == a.provider[8:], "Library version mismatch")
            version = a.provider[8:]
        else:
            board.inv.contract(a.provider)
            if not version and a.provider in selected and a.choice != "draft":
                version = digest(encode(selected[a.provider]))
        if a.retrieval is not None:
            if a.from_target is not None and not a.provider.startswith("Library_"):
                require(a.provider in selected and version == digest(encode(selected[a.provider])),
                        "Provider changed. Refresh find")
            version = knowledge_events.receipt_version(board.inv.home, a.retrieval, a.target,
                                                        a.provider, a.hit, a.name, version,
                                                        source_target=a.from_target)
            if a.choice == "import" and not a.provider.startswith("Library_") and version:
                require(a.provider in selected and version == digest(encode(selected[a.provider])),
                        "Provider changed. Refresh find")
        references = list(dict.fromkeys(digest(r.encode()) for r in a.ref or [] if r))
        answer = tr.emit("helper_decision", target_ids=[a.target], provider=a.provider,
                         choice=a.choice, reason=a.reason, name=a.name, version=version, source="declared",
                         knowledge_sources=sorted(set(a.source or [])), hit_id=a.hit, retrieval_id=a.retrieval,
                         retrieval_target=a.from_target,
                         reference_hash=references[-1] if references else None, reference_hashes=references)
    elif op == "draft":
        draft = board.read()["drafts"][a.id]
        require(a.version == draft["version"], "Draft changed. Refresh find")
        if a.target:
            board.inv.contract(a.target)
        tr.emit("draft_read", provider=a.id, version=a.version, board_seq=draft["seq"],
                access=knowledge_events.body_access("draft", draft["text"]),
                target_ids=[a.target] if a.target else [])
        print(draft["text"], end="")
        return
    elif op == "submit":
        answer = board.submit(json.loads(a.file.read_bytes()), a.timeout, a.resident, a.auto, a.partial)
    elif op == "worker":
        if os.getenv('PM_QUEUE_WORKERS','0') != '0':
            index = os.getenv('PM_QUEUE_INDEX','')
            require(index.isdigit() and 0 <= int(index) < int(os.environ['PM_QUEUE_WORKERS']),
                    'Queue workers are already managed by the supervisor')
            # Kernel leases prevent duplicate consumers across supervisor retries.
            lease = (board.inv.home/f'queue-worker-{int(index)}.lock').open('a')
            fcntl.flock(lease,fcntl.LOCK_EX | fcntl.LOCK_NB)
            tr.emit('queue_worker_ready', worker_index=int(index))
        while True:
            if os.getenv('PM_QUEUE_INDEX') and schedule.remaining() <= 0:
                return
            if shutil.disk_usage(ROOT).free < a.floor_gib*2**30 or os.statvfs(ROOT).f_favail < 10000:
                raise RuntimeError("Low storage. Resume worker after recovery")
            job = board.run_one()
            if a.once:
                answer = job
                break
            if not job:
                time.sleep(1)
    elif op == "poll":
        answer = board.poll(a.ids, a.wait)
    else:
        params = vars(a)
        params.pop("synthetic")
        if op == "plan":
            params["worker"] = "coordinator"
        if op == "share":
            params["text"] = params.pop("file").read_text()
        answer = board.update(**params)
    if op in ("brief", "tasks", "events"):
        page = answer["events"] if op == "brief" else answer if op == "events" else []
        tasks = answer["suggested"] if op == "brief" else answer if op == "tasks" else []
        tr.emit("board_view", view=op, event_seqs=[e["seq"] for e in page],
                target_ids=[t["id"] for t in tasks], view_hash=tr.fingerprint(answer))
    print(answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False))
