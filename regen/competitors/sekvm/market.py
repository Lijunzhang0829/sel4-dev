"""Frozen SeKVM Hunt rules. Only public contracts enter pricing."""
import re


def prices(contracts):
    # Sort by a reproducible syntax proxy, preserving equal scores.
    scores = {}
    for row in contracts:
        text = row["statement"]
        tokens = re.findall(r"\w+|[^\s\w]", text)
        scores[row["id"]] = len(tokens) + 8 * len(re.findall(r"\b(?:forall|exists|match)\b|->", text))
    levels = sorted(set(scores.values()))
    ranks = {v: i for i, v in enumerate(levels)}
    return {k: 500 + 100 * (10 * ranks[v] // max(1, len(levels)-1))
            for k, v in scores.items()}


def view(s, cfg, actor, op, args):
    if op == "balance":
        return dict(balance=s["balance"][actor], fees_total=s["fees"],
                    bonus=s.get("bonus", {}).get(actor, 0),
                    locks=[k for k,v in s["locks"].items() if v["actor"] == actor])
    if op == "leaderboard":
        return sorted(s["balance"].items(), key=lambda x: (-x[1], x[0]))
    if op == "offers":
        return {k:v for k,v in s["requests"].items() if k not in s["paid"]}
    if op not in ("market", "opportunities"):
        raise ValueError("unknown market operation")
    if len(args)>2:
        raise ValueError("market [limit [offset]]")
    limit, offset = int(args[0]) if args else 20, int(args[1]) if len(args)>1 else 0
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("invalid page")
    rows = []
    for k, amount in s["prices"].items():
        lock = s["locks"].get(k)
        if k in s["paid"] or (op == "opportunities" and lock and lock["actor"] != actor):
            continue
        req = s["requests"].get(k)
        rows.append(dict(id=k, price=amount, fee=(amount+9)//10, lock=lock,
                         file=cfg["files"].get(k), request=req))
    rows.sort(key=lambda r:(not bool(r["request"]),-r["price"],r["id"]))
    return dict(open=len(rows), items=rows[offset:offset+limit])


def finish(s, cfg, now, started):
    if len(s["completed"]) != len(cfg["targets"]) or "bonus" in s:
        return
    duration = cfg["seconds"]
    remaining = max(0, min(duration, int(started + duration - now)))
    # Provisional until cold validation passes. No spendable bonus during solving.
    per_agent = sum(cfg["prices"].values()) * remaining // (10*duration*len(s["agents"]))
    s["bonus"] = dict.fromkeys(s["agents"], per_agent)
    for agent in s["agents"]:
        s["balance"][agent] += per_agent
