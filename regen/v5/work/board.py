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

from native import Inventory, ROOT, atomic, digest, encode, require

WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9']+")
LEMMA = re.compile(r"(?m)^\s*(?:lemma|theorem|corollary)\s+([\w']+)")


def terms(text):
    return {t.lower() for t in WORD.findall(text)} - {
        "lemma", "theorem", "corres", "longrightarrow", "and", "top", "lambda", "def"}


def plan(contracts, workers):
    """Group related targets greedily, using only names and frozen statements."""
    require(len(workers) == len(set(workers)) and all(
        re.fullmatch(r"[A-Za-z][\w-]{0,47}", w) for w in workers), "Invalid worker names")
    require(0 < len(workers) <= len(contracts), "Invalid worker count")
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
        self.jobs = inv.home / "jobs"
        self.jobs.mkdir(exist_ok=True)

    def read(self):
        return json.loads(self.file.read_bytes()) if self.file.exists() else dict(
            owners={}, drafts={}, needs={}, events=[])

    def update(self, action, worker, ids=(), *, text="", provider=None, previous=None, workers=()):
        with self.inv.lock():
            data = self.read()
            owners = data["owners"]
            selected = self.inv.selected()
            for k in ids:
                self.inv.contract(k)
            event = dict(action=action, worker=worker, ids=list(ids), time=time.time(),
                         seq=len(data["events"])+1)
            if action == "plan":
                require(not owners, "Already planned. Use assign for transfers")
                data["owners"] = plan(self.inv.spec["contracts"], workers)
                event["workers"] = workers
            else:
                require(owners and worker in data["events"][0]["workers"], "Unknown worker")
                if action == "assign":
                    require(all(owners[k] == previous and k not in selected for k in ids),
                            "Owner changed or already selected")
                    event["previous"] = previous
                    owners.update(dict.fromkeys(ids, worker))
                elif action == "share":
                    k, = ids
                    require(owners[k] == worker and k not in selected, "Expected own open task")
                    require(text.strip(), "Empty draft")
                    version = digest(text.encode())
                    data["drafts"][k] = dict(version=version, seq=event["seq"], text=text)
                    event["version"] = version
                elif action == "need":
                    k, = ids
                    require(owners[k] == worker and k not in selected, "Expected own open task")
                    self.inv.contract(provider)
                    require(provider != k, "Self demand")
                    data["needs"].setdefault(k, {})[provider] = text
                    event.update(provider=provider, reason=text)
                elif action == "note":
                    event["text"] = text
                else:
                    raise ValueError("Unknown board action")
            data["events"].append(event)
            atomic(self.file, data)
            return event

    def tasks(self, worker=None):
        data = self.read()
        selected = self.inv.selected()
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
        return sorted(rows, key=lambda x: (-len(x["requested_by"]), -len(x["ready"]), x["id"]))

    def find(self, query, target=None, limit=6):
        data = self.read()
        selected = self.inv.selected()
        wanted = terms(query)
        if target:
            wanted.update(terms(self.inv.contract(target)["statement"]))
        require(wanted and 0 < limit <= 50, "Provide search terms or a target, limit 1..50")
        hits = []
        for k, c in self.inv.by_id.items():
            if k == target:
                continue
            item = selected.get(k)
            draft = data["drafts"].get(k)
            state = "selected" if item else "draft" if draft else "planned"
            body = item["aux"] if item else draft["text"] if draft else ""
            for name, text in [(c["name"], c["statement"]), *declarations(body)]:
                head = re.split(r"(?m)^\s*(?:by|apply|proof)\b", text)[0]
                score = len(wanted & terms(head)) + 3*len(wanted & terms(name))
                if score:
                    hits.append(dict(id=k, owner=data["owners"].get(k), state=state,
                                     version=digest(encode(item)) if item else draft and draft["version"],
                                     name=name, score=score, preview=" ".join(head.split())[:220]))
        return sorted(hits, key=lambda h: (-h["score"], h["state"] != "selected", h["id"]))[:limit]

    def report(self):
        data = self.read()
        owners = data["owners"]
        selected = self.inv.selected()
        pairs = [(k, dep) for k, x in selected.items() for dep in x["imports"]]
        cross = [(k, dep) for k, dep in pairs if k in owners and dep in owners
                 and owners[k] != owners[dep]]
        timings = {}
        for log in (self.inv.log, ROOT / "state/probe/probes.jsonl"):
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
                        start = starts[row["run"]]
                        bucket["seconds"] += row["time"] - start["time"]
                        bucket["queue_seconds"] = bucket.get("queue_seconds", 0) + start["time"] - start["queued"]
                    else:
                        bucket["seconds"] += row["seconds"]
        return dict(total=len(self.inv.by_id), selected=len(selected),
                    by_current_owner=Counter(owners.get(k, "unassigned") for k in selected),
                    named_lemma_declarations=sum(len(LEMMA.findall(x["aux"])) for x in selected.values()),
                    direct_imports=len(pairs), cross_owner_imports=len(cross),
                    cross_owner_consumers=len({k for k, _ in cross}),
                    open_tasks_with_requests=sum(bool(t["requested_by"]) for t in self.tasks()),
                    jobs=Counter(j["state"] for j in self.poll([], 0)), timings=timings,
                    built_link=self.inv.built.is_symlink(), independent_audit="pending")

    def submit(self, targets, timeout, resident):
        require(isinstance(targets, dict) and targets and timeout > 0, "Expected batch and timeout")
        for k in targets:
            self.inv.contract(k)
        job = digest(encode([self.inv.spec["benchmark_id"], targets, timeout, resident, uuid.uuid4().hex]))
        path = self.jobs / (job + ".json")
        atomic(path, dict(id=job, state="queued", inputs=targets, submitted=time.time(),
                          timeout=timeout, resident=resident))
        return job

    def run_one(self):
        # Per-job locks are released on process death. An interrupted job is
        # rechecked from immutable inputs. Accept is idempotent for identical bytes.
        for path in sorted(self.jobs.glob("*.json"), key=lambda p: p.stat().st_mtime_ns):
            with path.with_suffix(".lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                job = json.loads(path.read_bytes())
                if job["state"] not in ("queued", "running"):
                    continue
                job.update(state="running", started=time.time(), attempts=job.get("attempts", 0)+1)
                atomic(path, job)
                cmd = [sys.executable, str(ROOT / "native.py")]
                if self.inv.scope == "synthetic":
                    cmd.append("--synthetic")
                check = cmd + ["check-batch", "-", "--timeout", str(job["timeout"])]
                if job["resident"]:
                    check.append("--resident")
                result = subprocess.run(check, input=encode(job["inputs"]), capture_output=True)
                run = result.stdout.decode(errors="replace").partition(" ")[0]
                if re.fullmatch("[a-f0-9]{32}", run):
                    job["run"] = run
                if not result.returncode and "run" in job:
                    result = subprocess.run(cmd + ["accept", run], capture_output=True)
                    job["state"] = "conflict" if result.returncode else "accepted"
                else:
                    job["state"] = "failed"
                job.update(finished=time.time(), diagnostic=result.stderr.decode(errors="replace")[-1500:])
                atomic(path, job)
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

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic", action="store_true")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("report")
    sub.add_parser("plan").add_argument("workers", nargs="+")
    sub.add_parser("tasks").add_argument("worker", nargs="?")
    sub.add_parser("events").add_argument("--since", type=int, default=0)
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
    p.add_argument("--target")
    p.add_argument("--limit", type=int, default=6)
    p = sub.add_parser("draft")
    p.add_argument("id")
    p.add_argument("version")
    p = sub.add_parser("submit")
    p.add_argument("file", type=Path)
    p.add_argument("--timeout", type=int, default=4500)
    p.add_argument("--resident", action="store_true")
    p = sub.add_parser("worker")
    p.add_argument("--once", action="store_true")
    p.add_argument("--floor-gib", type=float, default=15)
    p = sub.add_parser("poll")
    p.add_argument("ids", nargs="*")
    p.add_argument("--wait", type=float, default=0)
    a = parser.parse_args()
    board = Board(Inventory(a.synthetic))
    op = a.action
    if op == "report":
        answer = board.report()
    elif op == "tasks":
        answer = board.tasks(a.worker)
    elif op == "events":
        answer = board.read()["events"][a.since:]
    elif op == "find":
        answer = board.find(a.query, a.target, a.limit)
    elif op == "draft":
        draft = board.read()["drafts"][a.id]
        require(a.version == draft["version"], "Draft changed. Refresh find")
        print(draft["text"], end="")
        return
    elif op == "submit":
        answer = board.submit(json.loads(a.file.read_bytes()), a.timeout, a.resident)
    elif op == "worker":
        while True:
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
    print(answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False))
