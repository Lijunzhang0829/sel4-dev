"""Frozen method layer. The Basic CLI alone checks and selects proofs."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

TASK = Path(__file__).resolve().parent
WORK = Path("/work")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def initial(config):
    agents = config["roles"]
    state = dict(benchmark=config["benchmark"], method=config["method"], agents=agents,
                 completed={}, events=[])
    if config["method"] == "hunt":
        state.update(prices=config["prices"], balance=dict.fromkeys(agents, config["wallet"]),
                     locks={}, requests={}, paid={}, fees=0)
    else:
        state.update(plan="", teams={}, owners={}, ready={})
    return state


def take(args, count):
    require(len(args) == count, "wrong argument count, see /task/METHOD.md")
    return args


def alpha(s, actor, op, args, targets):
    roles = s["agents"]
    role = roles[actor]
    if op == "plan":
        text, = take(args, 1)
        require(role == "architect" and text.strip(), "architect plan required")
        s["plan"] = text
    elif op == "team":
        lead, worker = take(args, 2)
        require(role == "orchestrator" and roles.get(lead) == "lead"
                and roles.get(worker) == "worker", "invalid team")
        require(worker not in s["owners"].values(), "release assignments first")
        s["teams"][worker] = lead
    elif op in ("assign", "release"):
        worker, *keys = args
        require(s["plan"] and s["teams"].get(worker) == actor and keys, "need plan and own team")
        for k in keys:
            require(k in targets and k not in s["completed"], "invalid or closed target")
            if op == "assign":
                require(k not in s["owners"], "already assigned: " + k)
                s["owners"][k] = worker
            else:
                require(s["owners"].get(k) == worker, "wrong owner")
                s["owners"].pop(k)
                s["ready"].pop(k, None)
    elif op == "return":
        key, reason = take(args, 2)
        require(role == "integrator" and key in s["ready"] and reason.strip(), "need review reason")
        del s["ready"][key]
    elif op == "announce":
        text, = take(args, 1)
        require(text.strip(), "empty announcement")
    else:
        raise ValueError("unknown alpha operation")


def expire(s, now):
    for key, lock in list(s["locks"].items()):
        if lock["until"] <= now:
            del s["locks"][key]


def hunt(s, actor, op, args, now):
    expire(s, now)
    if op == "post":
        parent, amount, statement = take(args, 3)
        require(parent in s["prices"] and parent not in s["requests"]
                and parent not in s["completed"], "need open root")
        require(re.fullmatch(r'lemma [A-Za-z][\w\']*:\s*"[^"]+"', statement), "use a named lemma with a quoted proposition")
        require(all(r["statement"] != statement for r in s["requests"].values()), "already posted")
        price = int(amount)
        require(0 < price <= s["balance"][actor], "bad escrow")
        s["balance"][actor] -= price
        k = "aux" + str(len(s["requests"]) + 1)
        s["prices"][k] = price
        s["requests"][k] = dict(parent=parent, creator=actor, statement=statement, offers={})
        return k
    if op == "offer":
        key, proof = take(args, 2)
        require(key in s["requests"] and key not in s["paid"] and proof.strip() and len(proof.splitlines()) == 1, "need open helper")
        req = s["requests"][key]
        req["offers"][actor] = req["statement"] + " " + proof.strip()
        return req["offers"][actor]
    if op == "lock":
        key, = take(args, 1)
        require(key in s["prices"] and key not in s["paid"] and key not in s["locks"], "not available")
        require(sum(x["actor"] == actor for x in s["locks"].values()) < 10, "lock limit")
        fee = (s["prices"][key] + 9) // 10
        require(s["balance"][actor] >= fee, "insufficient balance")
        s["balance"][actor] -= fee
        s["fees"] += fee
        s["locks"][key] = dict(actor=actor, until=now + 86400)
    else:
        raise ValueError("unknown hunt operation")


def pay(s, k, solver, run):
    require(k not in s["paid"], "already collected")
    owner = s["locks"].pop(k, {}).get("actor", solver)
    s["balance"][owner] += s["prices"][k]
    s["paid"][k] = dict(solver=solver, recipient=owner, run=run, amount=s["prices"][k])


def receipt(work, benchmark, run):
    require(re.fullmatch("[a-f0-9]{32}", run), "full check run ID required")
    folder = work / "state/refine/runs" / run
    row = json.loads((folder / "result.json").read_bytes())
    require(row["benchmark_id"] == benchmark and row["run"] == run and
            row["operation"] in ("check", "check-batch") and
            row["status"] in ("passed", "partial"), "need successful Basic check")
    items = json.loads((folder / "submission.json").read_bytes())
    if row["operation"] == "check":
        items = {row["target"]: items}
    partial = row["status"] == "partial"
    if partial:
        items = {k: items[k] for k in row["verified"]}
    require(items, "empty verified subset")
    return items, partial


def submit(work, s, actor, op, args, now):
    run, = take(args, 1)
    items, partial = receipt(work, s["benchmark"], run)
    if os.getenv("CODEX_THREAD_ID") and (op == "submit" or s["method"] == "hunt"):
        row = json.loads((work / "state/refine/runs" / run / "result.json").read_bytes())
        require(row.get("thread_id") == os.getenv("CODEX_THREAD_ID"), "submit only your own check")
    require(not s["completed"].keys() & items.keys(), "target already committed")
    if s["method"] == "alpha":
        if op == "submit":
            for k in items:
                require(s["owners"].get(k) == actor and k not in s["ready"], "wrong writer or pending review")
                s["ready"][k] = run
            return list(items)
        require(s["agents"][actor] == "integrator" and
                all(s["ready"].get(k) == run for k in items), "integrator needs matching submissions")
        for k in items:
            del s["ready"][k]
            del s["owners"][k]
    else:
        require(op == "commit", "hunters commit directly")
        expire(s, now)
        for k, item in items.items():
            pay(s, k, actor, run)
            for h, req in s["requests"].items():
                if h in s["paid"]:
                    continue
                for solver, text in req["offers"].items():
                    if text in item["aux"].splitlines():
                        pay(s, h, solver, run)
                        break
    # Persist the new state only after native acceptance. Identical re-accepts
    # are idempotent if the process died between native and ledger writes.
    subprocess.run([str(work / "pm"), "accept", run] + (["--partial"] if partial else []),
                   cwd=work, check=True)
    s["completed"].update(dict.fromkeys(items, run))
    return list(items)


def transact(work, config, actor, op, args):
    require(actor in config["roles"], "unknown actor")
    folder = work / "files/.coord"
    folder.mkdir(exist_ok=True)
    path = folder / "ledger.json"
    with (folder / "mutex").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = time.time()
        s = json.loads(path.read_bytes()) if path.exists() else initial(config)
        require(s["benchmark"] == config["benchmark"] and s["method"] == config["method"], "wrong ledger")
        if s["method"] == "hunt":
            expire(s, now)
        if op == "status":
            return {**s, "events": s["events"][-10:]}
        thread = os.getenv("CODEX_THREAD_ID")
        if thread:
            bindings = s.setdefault("threads", {})
            require(bindings.get(actor, thread) == thread, "actor already in use")
            require(actor in bindings or thread not in bindings.values(), "one role per thread")
            bindings[actor] = thread
        if op in ("submit", "commit"):
            result = submit(work, s, actor, op, args, now)
        elif s["method"] == "alpha":
            result = alpha(s, actor, op, args, config["targets"])
        else:
            result = hunt(s, actor, op, args, now)
        s["events"].append(dict(at=now, thread=thread, actor=actor, op=op, args=args, result=result))
        tmp = folder / uuid.uuid4().hex
        tmp.write_text(json.dumps(s, ensure_ascii=False))
        os.replace(tmp, path)
        return result or "ok"


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("actor")
    cli.add_argument("operation")
    cli.add_argument("args", nargs="*")
    a = cli.parse_args()
    try:
        print(json.dumps(transact(WORK, json.loads((TASK / "method.json").read_bytes()),
                                  a.actor, a.operation, a.args), ensure_ascii=False))
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as e:
        cli.error(str(e))
