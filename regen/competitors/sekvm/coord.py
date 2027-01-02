"""Frozen method layer. The Basic CLI alone checks and selects proofs."""
import argparse
from datetime import datetime
if __package__:
    from . import market
else:
    import market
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
        state.update(prices=config["prices"].copy(), balance=dict.fromkeys(agents, config["wallet"]),
                     locks={}, requests={}, paid={}, fees=0)
    else:
        state.update(plan="", teams={}, owners={}, ready={})
    return state


def take(args, count):
    require(len(args) == count, "wrong argument count, see /method/METHOD.md")
    return args


def alpha(s, actor, op, args, targets):
    roles = s["agents"]
    role = roles[actor]
    if op in ("assign","release") and len(args)>1:
        files = json.loads((TASK/"method.json").read_bytes())["files"]
        group = {files[k] for k in args[1:]}
        args = [args[0]] + [k for k in targets if files[k] in group and k not in s["completed"]]
        require(len(args)>1, "no open targets in these files")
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
        require(re.fullmatch(r"Lemma pm_\w+ : [^\n]+", statement) and not statement.endswith("."), "use Lemma pm_name : proposition without final period")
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
        req["offers"][actor] = req["statement"] + ". Proof. " + proof.strip() + " Qed."
        return req["offers"][actor]
    if op == "lock":
        require(1 <= len(args) <= 10 and len(set(args)) == len(args), "use 1-10 distinct IDs")
        if len(args)>1:
            # transact writes only after every lock succeeds.
            for key in args:
                hunt(s,actor,op,[key],now)
            return {k:s["locks"][k] for k in args}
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
    row=json.loads(subprocess.check_output([str(work/"pm"),"inspect",run],cwd=work))
    require(row["kind"] in ("check","check-batch") and row["batch"], "need a successful Basic receipt")
    return row["batch"], bool(row.get("failures") or row.get("pending"))


def submit(work, s, actor, op, args, now):
    run, = take(args, 1)
    items, partial = receipt(work, s["benchmark"], run)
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
                if h in s["paid"] or req["parent"] != k:
                    continue
                for solver, text in req["offers"].items():
                    if text == item["aux"].strip():
                        pay(s, h, solver, run)
                        break
    # Persist only after acceptance. The external audit rejects ledger drift.
    subprocess.run([str(work / "pm"), "accept", run] + (["--partial"] if partial else []),
                   cwd=work, check=True)
    s["completed"].update(dict.fromkeys(items, run))
    return list(items)


def start_time():
    protocol = json.loads(Path("/protocol.json").read_text())
    return datetime.fromisoformat(protocol["started_at"]).timestamp()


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
            if op in ("market","opportunities","offers","balance","leaderboard"):
                return market.view(s,config,actor,op,args)
        if op == "summary":
            return dict(completed=len(s["completed"]), roles=list(s.get("threads",{})), recent=s["events"][-3:],
                        ready=s.get("ready"), locks=s.get("locks"), balance=s.get("balance"))
        if op == "status":
            return {**s, "events": s["events"][-10:]}
        thread = os.getenv("CODEX_THREAD_ID")
        require(thread, "write operations need a Codex session")
        if thread:
            bindings = s.setdefault("threads", {})
            require(bindings.get(actor, thread) == thread, "actor already in use")
            require(actor in bindings or thread not in bindings.values(), "one role per thread")
            bindings[actor] = thread
        if op in ("submit", "commit"):
            if s["method"]=="hunt":
                started = start_time()
                old=s["balance"][actor]
            result = submit(work, s, actor, op, args, now)
            if s["method"]=="hunt":
                now=time.time()
                market.finish(s,config,now,started)
                result=dict(ids=result, credited=s["balance"][actor]-old,
                            balance=s["balance"][actor], bonus=s.get("bonus",{}),
                            open_requests=[k for k in s["requests"] if k not in s["paid"]])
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
