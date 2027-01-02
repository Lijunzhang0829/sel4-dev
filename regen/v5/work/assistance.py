"""Versioned subgoals on the shared board. No proof credit or selection writes."""
import json
import os
from pathlib import Path
import re
import time

if __package__:
    from .native import ROOT, atomic, digest, encode, require, tr
else:
    from native import ROOT, atomic, digest, encode, require, tr


WORKING = ("assigned", "in_progress")
OPEN = (*WORKING, "completed")  # completed means a draft awaits its owner's review


def parser(sub):
    commands = sub.add_parser("assist", help=__doc__).add_subparsers(dest="mode", required=True)
    p = commands.add_parser("create", help="Delegate a precise subgoal of an open target")
    p.add_argument("target")
    p.add_argument("helper")
    p.add_argument("statement")
    p.add_argument("--dep", action="append", default=[], help="Selected import (repeatable)")
    p.add_argument("--context", type=Path, help="Additional local context file")
    p = commands.add_parser("factor", help="Prepare an unverified single-target Library proposal on stdout")
    p.add_argument("id")
    p.add_argument("file", type=Path, help="Single-target batch JSON containing the intact delivery")
    p.add_argument("--prefix", action="store_true", help="Include preceding aux and all target imports")
    p = commands.add_parser("list")
    p.add_argument("worker", nargs="?")
    p.add_argument("--all", action="store_true", help="Include closed subgoals")
    for mode in ("show", "progress", "handoff", "complete", "integrate", "cancel"):
        p = commands.add_parser(mode)
        p.add_argument("id")
        if mode == "handoff":
            p.add_argument("helper")
        if mode == "complete":
            p.add_argument("file", type=Path, help="Unverified draft for the owner")
            p.add_argument("--probe", help="ID of a matching raw helper probe for this file")
        elif mode != "show":
            p.add_argument("note")


def _file(path):
    resolved = path.resolve(strict=True)
    require(ROOT in resolved.parents and resolved.is_file(), "Expected a file in /work")
    content = resolved.read_bytes()
    require(content.strip(), "Empty assistance file")
    return dict(path=str(resolved.relative_to(ROOT)), sha256=digest(content))


def _check_prefix(inv, selected, task, prefix):
    # The probe client appends exactly one newline to each imported source block.
    blocks = {digest(p[:-1].encode()) for p in prefix if p.endswith("\n")}
    if task["context"]:
        require(task["context"]["sha256"] in blocks, "Missing context file in probe --prefix")
    for key in task["versions"]:
        item = selected[key]
        source = "\n".join([item["aux"], inv.contract(key)["statement"], item["proof"]])
        require(digest(source.encode()) in blocks
                and all(digest(lib["aux"].encode()) in blocks for lib in item.get("libraries", [])),
                f"Missing or changed probe dependency {key}")


def _probe(inv, selected, probe_id, task):
    """Attach observed exploratory status, never a caller-provided verdict."""
    require(re.fullmatch("[0-9a-f]{32}", probe_id), "Invalid probe ID")
    for log in (ROOT / "state").glob("probe*/probes.jsonl"):
        request = log.parent / probe_id / "input"
        if not request.is_file():
            continue
        with log.open("rb") as stream:
            for line in stream:
                if probe_id.encode() not in line or not line.endswith(b"\n"):
                    continue
                row = json.loads(line)
                if row.get("probe_id") != probe_id or row.get("status") == "running":
                    continue
                require(row.get("agent_id") == task["helper"]
                        and row.get("logical_target") == task["target"]
                        and row.get("probe_purpose") == "helper"
                        and row.get("queued", 0) >= task["assigned_at"]
                        and row.get("publishable") is False
                        and row.get("status") in ("finished", "partial", "error", "timeout"),
                        "Expected this assignment's helper probe")
                raw = request.read_bytes().decode()
                require(raw.startswith(probe_id) and len(raw) > 34, "Invalid probe input")
                *prefix, body = raw[34:].split(chr(1))
                require(row.get("request_hash") == tr.fingerprint([raw[33], prefix, body])
                        and row.get("context_hash") == tr.fingerprint([raw[33], prefix])
                        and digest(body.encode()) == task["artifact"]["sha256"],
                        "Probe input differs from draft")
                _check_prefix(inv, selected, task, prefix)
                return dict(probe_id=probe_id, status=row["status"], publishable=False,
                            request_hash=row["request_hash"], context_hash=row["context_hash"],
                            lane=log.parent.name, agent_id=task["helper"])
    raise ValueError("Helper probe result unavailable")


def _record(board, data, task, mode, actor, note="", *, access=None):
    stamp = time.time()
    task.update(seq=len(data["events"]) + 1, updated=stamp)
    event = dict(action="assist_" + mode, worker=actor, ids=[task["target"]],
                 time=stamp, seq=task["seq"], assist_id=task["id"], status=task["status"],
                 owner=task["owner"], helper=task["helper"], context_version=task["context_version"],
                 statement_hash=digest(task["statement"].encode()), publishable=False)
    if mode == "stale":
        event["reason"] = task["reason"]
    if "artifact" in task:
        event.update(file_hash=task["artifact"]["sha256"], probe=task.get("probe"))
        if mode == "complete":
            event.update(file_bytes=task["file_bytes"], declaration_hashes=task["declaration_hashes"])
    data["events"].append(dict(event, text=note))
    atomic(board.file, data)
    if access:
        event["access"] = access
    tr.emit("board_" + event["action"], target_ids=event["ids"], **event)
    return task


def _stale(task, selected):
    if task["target"] in selected:
        return "target_selected"
    for key, version in task["versions"].items():
        if key not in selected or digest(encode(selected[key])) != version:
            return "dependency_changed"
    for field in ("context", "artifact"):
        if task.get(field):
            try:
                if _file(ROOT / task[field]["path"]) == task[field]:
                    continue
            except (OSError, ValueError, RuntimeError):
                pass
            return field + "_changed"


def snapshot(board):
    """Caller holds the inventory lock. A stale draft cannot revive on a later read."""
    data, selected = board.read(), board.inv.selected()
    for task in data.get("assistance", {}).values():
        if task["status"] in OPEN:
            reason = _stale(task, selected)
            if reason:
                task.update(status="stale", reason=reason)
                _record(board, data, task, "stale", "board", reason)
    return data, selected


def transfer(data, event):
    """Apply role changes to open subgoals in the same board commit as assign/retire."""
    for task in data.get("assistance", {}).values():
        if task["status"] not in OPEN:
            continue
        owner = data["owners"][task["target"]]
        retired = (event["action"] == "retire" and task["helper"] == event["worker"]
                   and task["status"] in WORKING)
        if owner == task["owner"] and not retired:
            continue
        if retired:
            task.update(previous_helper=task["helper"], helper=event["successor"],
                        status="assigned", assigned_at=event["time"])
        task.update(owner=owner, seq=event["seq"], updated=event["time"])
        event.setdefault("assistance", []).append(task["id"])


def tasks(data, worker=None, include_closed=False):
    return [t for t in data.get("assistance", {}).values()
            if (include_closed or t["status"] in OPEN)
            and worker in (None, t["helper"], t["owner"])]


def transfer_advice(candidates, assists):
    """Separate ready work with open subgoals from routine transfers."""
    counts = {}
    for task in assists:
        if task["status"] not in OPEN:
            continue
        row = counts.setdefault(task["target"], dict(target=task["target"],
                                owner=task["owner"], working=0, awaiting_review=0))
        row["working" if task["status"] in WORKING else "awaiting_review"] += 1
    transfer = [k for k in candidates if k not in counts]
    joint = [counts[k] for k in candidates if k in counts]
    return transfer, joint[:5]


def summary(task):
    row = {k: task[k] for k in ("id", "target", "owner", "helper", "status", "seq",
                                "context_version", "publishable")}
    row["statement_preview"] = task["statement"][:160]
    if "previous_helper" in task:
        row["previous_helper"] = task["previous_helper"]
    for field in ("progress", "handoff", "reason"):
        if field in task:
            row[field + "_preview"] = task[field][:120]
    if "probe" in task:
        row["probe_status"] = task["probe"]["status"]
    return row


def handoff(data, worker, target=None):
    rows = [t for t in tasks(data, worker) if target is None or t["target"] == target]
    if not rows:
        return {}
    rows.sort(key=lambda t: (t["status"] != "completed", -t["seq"]))
    return dict(assist_count=len(rows), assists=[summary(t) for t in rows[:4]])


def _create(inv, data, selected, args, active):
    require(args.helper in active, "Expected an active helper")
    contract = inv.contract(args.target)
    require(args.target not in selected, "Expected an open target")
    require(args.statement.strip(), "Expected an exact subgoal statement")
    require(all(k in selected for k in args.dep), "Use selected imports only")
    order = inv.sources(selected, args.dep)[1] if args.dep else []
    versions = {k: digest(encode(selected[k])) for k in order}
    context = _file(args.context) if args.context else None
    version = tr.fingerprint([inv.spec["benchmark_id"], contract, args.dep, versions,
                              context and context["sha256"]])
    require(not any(t["context_version"] == version and t["statement"] == args.statement
                    for t in tasks(data)), "Subgoal already open in this context")
    key = "a" + str(len(data["events"]) + 1)
    task = dict(id=key, target=args.target, owner=data["owners"][args.target],
                helper=args.helper, statement=args.statement, status="assigned",
                assigned_at=time.time(), context_version=version, context=context,
                imports=args.dep, versions=versions, publishable=False)
    data.setdefault("assistance", {})[key] = task
    return task


def factor_candidate(item, artifact, imports, arch, prefix=False):
    """Produce a proposal only. The ordinary checker still validates both theories."""
    if __package__:
        from .native import libraries, library_name, validate
    else:
        from native import libraries, library_name, validate
    require(isinstance(item, dict) and {"aux","imports","proof"} <= item.keys()
            and not item.keys() - {"aux","imports","proof","libraries"}
            and isinstance(item["aux"], str) and isinstance(item["proof"], str)
            and isinstance(item["imports"], list)
            and all(isinstance(k, str) for k in item["imports"]), "Invalid proposal")
    validate(item)
    aux = item["aux"]
    block = artifact.strip()
    require(block and aux.count(block) == 1, "Expected one intact delivery in target aux")
    start = aux.index(block)
    end = start + len(block)
    require(not aux[aux.rfind("\n", 0, start)+1:start].strip()
            and not aux[end:].split("\n", 1)[0].strip(), "Delivery must occupy complete lines")
    if prefix:
        start = 0
        imports = item["imports"]
    lib = dict(arch=arch, imports=list(imports), aux=aux[start:end])
    name = library_name(lib)
    require(name not in libraries(item), "Library already present")
    proposal = dict(item, aux=aux[:start]+aux[end:], libraries=[*item.get("libraries", []), lib])
    libraries(proposal)
    return proposal, name


def check_sibling_refs(proposal):
    """Conservative typo guard only. Sibling libraries cannot import each other."""
    *siblings, candidate = proposal["libraries"]
    if not siblings:
        return
    names = set()
    for lib in siblings:
        for kind, name in re.findall(
                r"(?m)^[ \t]*(lemma|lemmas|theorem|corollary|definition|abbreviation)\s+([\w']+)",
                lib["aux"]):
            names.add(name)
            if kind == "definition":
                names.add(name + "_def")
    hits = sorted(names.intersection(re.findall(r"[\w']+", candidate["aux"])))
    require(not hits, "Possible sibling Library reference. Try an earlier delivery: "+", ".join(hits[:4]))


def _factor(board, data, selected, task, args, actor):
    target = task["target"]
    require(actor == data["owners"][target], "Only current owner may prepare the proposal")
    require(task["status"] in ("completed", "integrated") and not _stale(task, selected),
            "Expected current delivered draft and unchanged dependencies")
    require(args.prefix or not task["context"], "Local context requires explicit prefix mode")
    context = board.inv.contract(target)["context"]
    require(context in ([], ["context begin interpretation Arch ."]), "Unsupported declaration context")
    raw = (ROOT/task["artifact"]["path"]).read_bytes()
    require(digest(raw) == task["artifact"]["sha256"], "Delivery changed")
    proposal_path = args.file.resolve(strict=True)
    require(ROOT in proposal_path.parents and proposal_path.is_file(), "Expected a batch file in /work")
    batch = json.loads(proposal_path.read_bytes())
    require(isinstance(batch, dict) and set(batch)=={target}, "Supply a single target proposal")
    proposal, name = factor_candidate(batch[target], raw.decode(), task["imports"],
                                      bool(context), args.prefix)
    check_sibling_refs(proposal)
    require(all(k in selected for k in proposal["imports"]), "Use only selected dependencies")
    tr.emit("assist_factor", target_ids=[target], assist_id=task["id"], library=name,
            candidate=tr.fingerprint(proposal), prefix=args.prefix, publishable=False,
            moved_bytes=len(proposal["libraries"][-1]["aux"].encode()))
    return {target: proposal}


def run(board, args):
    with board.inv.lock():
        data, selected = snapshot(board)
        require(data["owners"], "Run plan first")
        active = data.get("active_workers", data["events"][0]["workers"])
        actor = os.getenv("PM_AGENT")
        mode = args.mode
        if mode == "list":
            return [summary(t) for t in tasks(data, args.worker, args.all)]
        if mode in ("create", "handoff"):
            require(actor == "main", "Coordinator operation")
        if mode == "create":
            task = _create(board.inv, data, selected, args, active)
            return _record(board, data, task, mode, actor)
        task = data.get("assistance", {}).get(args.id)
        require(task, "Unknown assistance ID")
        if mode == "factor":
            return _factor(board, data, selected, task, args, actor)
        if mode == "show":
            tr.emit("board_view", view="assist", event_seqs=[task["seq"]],
                    target_ids=[task["target"]], view_hash=tr.fingerprint(task))
            return task
        require(actor in active and task["status"] in OPEN, "Inactive worker or closed subgoal")
        access = None
        if mode != "complete":
            require(args.note.strip(), "Expected a nonempty note")
        if mode in ("progress", "complete", "handoff"):
            require(task["status"] in WORKING, "Draft already delivered")
            if mode == "handoff":
                require(args.helper in active and args.helper != task["helper"], "Expected a new helper")
                task.update(previous_helper=task["helper"], helper=args.helper, status="assigned",
                            assigned_at=time.time(), handoff=args.note)
            else:
                require(actor == task["helper"], "Assigned helper operation")
                if mode == "progress":
                    task.update(status="in_progress", progress=args.note)
                else:
                    if __package__:
                        from .knowledge_events import body_access
                    else:
                        from knowledge_events import body_access
                    artifact = _file(args.file)
                    data_bytes = (ROOT/artifact["path"]).read_bytes()
                    require(digest(data_bytes) == artifact["sha256"], "Delivery changed")
                    access = body_access("assist_complete", data_bytes.decode(errors="replace"))
                    task.update(status="completed", artifact=artifact, file_bytes=len(data_bytes),
                                declaration_hashes=[d["block"] for d in access["declarations"]])
                    if args.probe:
                        task["probe"] = _probe(board.inv, selected, args.probe, task)
        elif mode == "integrate":
            require(actor == task["owner"] and task["status"] == "completed",
                    "Only the owner can integrate a completed draft")
            task.update(status="integrated", integration=args.note)
        elif mode == "cancel":
            require(actor in ("main", task["owner"]), "Coordinator or owner operation")
            task.update(status="cancelled", reason=args.note)
        return _record(board, data, task, mode, actor, getattr(args, "note", ""), access=access)
