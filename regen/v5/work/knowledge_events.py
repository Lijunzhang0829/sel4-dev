"""Local prediction evidence. A probe or a ranking never grants proof credit."""
import fcntl
import hashlib
import json
import os
import re
import time

if __package__:
    from .native import atomic, require, tr
else:
    from native import atomic, require, tr


def policy(key, choices):
    mode = os.getenv(key, "on")
    require(mode in choices, f"Expected {key} in {choices}")
    return mode


def demand_mode():
    return policy("PM_KNOWLEDGE_DEMAND", ("off", "record", "on"))


def rank_mode():
    return policy("PM_REPOSITORY_RANKING", ("off", "shadow", "on"))


def _extract(meta, status, body, diagnostic):
    if __package__:
        from .knowledge_demand import analyze
    else:
        from knowledge_demand import analyze
    signal = analyze(meta, status, body, diagnostic.decode("utf-8", errors="replace"))
    signal["scope_versions"] = meta.get("scope_versions") or {}
    return signal


def _actor():
    identity = tr.identity()
    return (identity["thread_id"] or identity["agent_id"] or "")


def record(inv, meta, status, body, diagnostic, probe_event_id, arch):
    """Called after releasing the lane. The sidecar holds metadata only.
    Re-derive the signal from the original, immutable request at lookup time.
    """
    if (status not in ("partial", "error", "timeout") or
            meta["probe_purpose"] not in ("proof", "helper") or not meta.get("logical_target")):
        return
    mode = demand_mode()
    if mode == "off":
        return
    start = time.monotonic()
    signal = _extract(meta, status, body, diagnostic)
    target = meta["logical_target"]
    value = {k: meta.get(k) for k in ("logical_target","probe_id","probe_purpose","lane","context_hash",
                                     "request_hash","checker_id","ml_timeout","body_started","timeout_stage",
                                     "active_command","scope_versions")}
    value.update(probe_event_id=probe_event_id, status=status, arch=arch,
                 diagnostic_hash=hashlib.sha256(diagnostic).hexdigest(), signal_hash=tr.fingerprint(signal))
    demand_id = tr.emit("knowledge_demand", **value, target_ids=[target],
                        attempt_id=meta.get("attempt_id"), policy=mode,
                        kind=signal["kind"], actionable=signal["actionable"], line=signal["line"],
                        symbol_count=len(signal["symbols"]), has_goal=bool(signal["goal"]),
                        has_command=bool(signal["command"]), has_local=bool(signal["local"]),
                        has_missing=bool(signal["missing"]), publishable=False,
                        analysis_ms=round((time.monotonic()-start)*1000,3))
    if mode == "on":
        folder = inv.home / "demands"
        folder.mkdir(exist_ok=True)
        atomic(folder / (meta["probe_id"]+".json"),
               dict(value, demand_id=demand_id, actor=_actor(), campaign=tr.identity()["campaign_id"]))


def load(inv, probe_id, target):
    require(demand_mode() == "on", "Probe lookup requires PM_KNOWLEDGE_DEMAND=on")
    require(re.fullmatch("[0-9a-f]{32}",probe_id), "Expected a Probe ID")
    path = inv.home / "demands" / (probe_id+".json")
    require(path.is_file() and not path.is_symlink(), "No recorded proof demand for this Probe")
    row = json.loads(path.read_bytes())
    require(row["probe_id"]==probe_id and row["campaign"]==tr.identity()["campaign_id"]
            and row["actor"]==_actor(), "Different Probe owner or campaign")
    require(not target or target==row["logical_target"], "Probe belongs to another target")
    inv.contract(row["logical_target"])
    require(re.fullmatch(r"probe(?:-long|-[0-9]+)?", row["lane"]), "Invalid Probe lane")
    folder = inv.home.parent / row["lane"] / probe_id
    raw = (folder/"input").read_bytes()
    log = (folder/"diagnostic.log").read_bytes()
    require(len(raw)>=34 and raw[:32]==probe_id.encode() and raw[32] in b"SLWslw" and raw[33:34] in (b"0",b"1"),
            "Invalid Probe input")
    ctx = chr(raw[33])
    *parts, body = raw[34:].decode().split(chr(1))
    require(row["arch"]==(ctx=="1") and tr.fingerprint([ctx,parts,body])==row["request_hash"]
            and tr.fingerprint([ctx,parts])==row["context_hash"]
            and hashlib.sha256(log).hexdigest()==row["diagnostic_hash"], "Changed Probe evidence")
    signal = _extract(row,row["status"],body,log)
    require(tr.fingerprint(signal)==row["signal_hash"], "Incompatible Probe signal")
    return row,signal


def _ledger(home):
    actor = _actor()
    if not actor:
        return None
    folder = home/"exposure"
    folder.mkdir(exist_ok=True)
    return folder/(tr.fingerprint([tr.identity()["campaign_id"], actor])+".json")


def exposures(home):
    """Hints actually returned by this CLI only. Never replay a thread transcript."""
    path = _ledger(home)
    if not path or not path.exists():
        return set()
    rows = json.loads(path.read_bytes())
    if not isinstance(rows,list):
        raise ValueError("Invalid exposure data")
    return {tuple(r) for r in rows if isinstance(r,list) and len(r)==3 and all(isinstance(x,str) for x in r)}


def remember(home, keys):
    if not keys or os.getenv("PM_REPOSITORY_RANKING") == "off":
        return
    try:
        path = _ledger(home)
        if path is None:
            return
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            try:
                prior=exposures(home)
            except ValueError:
                prior=set()
            if not keys.issubset(prior):
                atomic(path,sorted(prior | keys))
    except OSError as exc:
        tr.emit("knowledge_unavailable", stage="exposure", reason=type(exc).__name__)


def rerank(inv, selected, target, hits, limit, intent, query, signal, experiment):
    """Opt-in shadowing preserves the returned baseline even when ranks differ."""
    mode = rank_mode()
    start = time.monotonic()
    effective = ("discover" if signal else "reuse") if intent == "auto" else intent
    report = dict(policy=mode, intent=intent, effective_intent=effective, status="disabled",
                  changed=False, pool_size=len(hits))
    experiment["_ranking"] = report
    if mode == "off":
        return hits
    try:
        if __package__:
            from . import knowledge_graph
        else:
            import knowledge_graph
        previous = exposures(inv.home) if effective == "reuse" else set()
        proposed, info = knowledge_graph.rerank(inv, selected, target, hits, limit, effective, signal,
                                                exposed=previous, query=query)
        report.update(status="fallback" if info.get("fallback") else "ranked",
                      graph=info.get("graph",{}),
                      candidates=info.get("candidates",len(hits)), scores=info["hits"],
                      exposure_count=len(previous))
        for entry in info["hits"]:
            if entry["old_position"] != entry["new_position"]:
                prior = hits[entry["new_position"] - 1]
                entry["baseline"] = {k: prior[k] for k in ("id", "name", "version")}
        if info.get("fallback"):
            report["reason"] = info["fallback"]
        return proposed if mode == "on" else hits
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, ArithmeticError, ImportError, AttributeError) as exc:
        # Optional ranking can never invalidate an otherwise usable retrieval.
        report.update(status="fallback", reason=type(exc).__name__, scores=[])
        return hits
    finally:
        report["rank_ms"]=round((time.monotonic()-start)*1000,3)


def visible(report, trace):
    """The hard cap on a mixed result can displace generated slots with definitions.
    Only count movements that survive that cap. Leave shadow positions hypothetical.
    """
    slots = [(i, h) for i, h in enumerate(trace, 1) if h.get("origin") == "generated"]
    report["generated_returned"] = len(slots)
    report["base_returned"] = len(trace) - len(slots)
    scores = [s for s in report.get("scores", ()) if s["new_position"] <= len(slots)]
    for score in scores:
        pos, hit = slots[score["new_position"] - 1]
        score.update(output_slot=pos, returned_hit_id=hit["hit_id"])
    moved = sum(s["new_position"] != s["old_position"] for s in scores)
    report.update(scores=scores, moved=moved, would_change=bool(moved),
                  changed=report["policy"] == "on" and bool(moved))
