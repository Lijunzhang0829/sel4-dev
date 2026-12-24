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

from native import health, routing, libraries, tr, Inventory, ROOT, atomic, digest, encode, require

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
                event.update(workers=workers, plan_hash=tr.fingerprint(data["owners"]), scope=self.inv.scope)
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
                    archive = self.inv.home / "drafts"
                    archive.mkdir(exist_ok=True)
                    atomic(archive / (version+".json"), text)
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
            tr.emit("board_"+action, target_ids=list(ids), **{k:v for k,v in event.items() if k not in ("text","reason")})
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
        catalog = {key:lib for item in selected.values() for key,lib in libraries(item).items()}
        for key,lib in catalog.items():
            for name,text in declarations(lib["aux"]):
                score = len(wanted & terms(text))+3*len(wanted & terms(name))
                if score:
                    hits.append(dict(id=key,owner=None,state="selected",version=key[8:],name=name,
                                     score=score,preview=" ".join(text.split())[:220],imports=lib["imports"]))
        return sorted(hits, key=lambda h: (-h["score"], h["state"] != "selected", h["id"]))[:limit]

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
        tasks = self.tasks()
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
        workers = set(self.read()["owners"].values())
        idle = sorted(workers-{t["owner"] for t in tasks})
        transfer = [t["id"] for t in tasks if not t["waiting"] and t["id"] not in busy] if idle else []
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
                      transferable=transfer[:5], open_tasks=len(tasks))
        tr.emit("management_advice", **report)
        return report

    def submit(self, targets, timeout, resident, auto=False, partial=False):
        require(not resident or os.getenv("PM_CHECKER_POLICY") != "fixed-cold", "Cold checks only")
        require(isinstance(targets, dict) and targets and timeout > 0, "Expected batch and timeout")
        for k in targets:
            self.inv.contract(k)
        entries = self.inv.selected()
        entries.update(targets)
        self.inv.sources(entries, sorted(targets))
        job = digest(encode([self.inv.spec["benchmark_id"], targets, timeout, resident, uuid.uuid4().hex]))
        path = self.jobs / (job + ".json")
        actor = tr.identity()
        attempt = actor["attempt_id"] or job
        tr.emit("job_submitted", job_id=job, attempt_id=attempt, target_ids=sorted(targets),
                candidate=digest(encode(targets)), resident=resident, allow_partial=partial, owner_at_submit=tr.owners(self.inv.home,targets))
        atomic(path, dict(id=job, submitter=actor, attempt_id=attempt, state="queued", inputs=targets, submitted=time.time(),
                          timeout=timeout, resident=resident, auto=auto, allow_partial=partial))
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
                if time.time() < job.get("retry_at", 0):
                    continue
                if job["state"] == "running":
                    tr.emit("job_abandoned", job_id=job["id"], execution_id=job.get("execution_id"))
                execution = uuid.uuid4().hex
                job.pop("run", None)
                job.update(execution_id=execution, state="running", started=time.time(), attempts=job.get("attempts", 0)+1)
                atomic(path, job)
                fields = dict(job_id=job["id"], execution_id=execution,
                              attempt_id=job.get("attempt_id", job["id"]),
                              target_ids=sorted(job["inputs"]), submitter=job.get("submitter"))
                tr.emit("job_claimed", **fields, number=job["attempts"],
                        age_s=job["started"]-job["submitted"],
                        first_claim=job["attempts"] == 1,
                        queue_wait_s=(job["started"]-job["submitted"] if job["attempts"] == 1 else None),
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
                if result.returncode and "run" in job:
                    failure = checked.get("infrastructure_error")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic", action="store_true")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("get-library").add_argument("name")
    prune = sub.add_parser("minimize")
    prune.add_argument("id")
    prune.add_argument("--limit",type=int,default=3)
    prune.add_argument("--timeout",type=int,default=300)
    sub.add_parser("pool")
    sub.add_parser("report")
    sub.add_parser("advise")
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
    p = sub.add_parser("decision")
    p.add_argument("target")
    p.add_argument("provider")
    p.add_argument("choice", choices=["import","template","local","reject","draft"])
    p.add_argument("--name")
    p.add_argument("--version")
    p.add_argument("--reason", choices=["simple","context","available","pending","mismatch","unknown"], default="unknown")
    p = sub.add_parser("draft")
    p.add_argument("id")
    p.add_argument("version")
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
    if op == "minimize":
        answer = minimize(board,a)
    elif op == "pool":
        answer = routing.pool(board.inv.home)
    elif op == "get-library":
        catalog = {key:lib for item in board.inv.selected().values() for key,lib in libraries(item).items()}
        answer = catalog[a.name]
    elif op == "advise":
        answer = board.advise()
    elif op == "report":
        answer = board.report()
    elif op == "tasks":
        answer = board.tasks(a.worker)
    elif op == "events":
        answer = board.read()["events"][a.since:]
    elif op == "find":
        start = time.monotonic()
        answer = board.find(a.query, a.target, a.limit)
        with (board.inv.home / "retrieval.jsonl").open("a") as log:
            print(json.dumps(dict(time=time.time(), seconds=time.monotonic()-start,
                                  target=a.target, hits=[h["id"] for h in answer],
                                  output_bytes=len(json.dumps(answer, ensure_ascii=False).encode()))), file=log)
        tr.emit("retrieved", target_ids=[a.target] if a.target else [],
                query_hash=digest(a.query.encode()), hits=[{k:h[k] for k in
                ("id","name","version","state","score")} for h in answer])
    elif op == "decision":
        board.inv.contract(a.target)
        board.inv.contract(a.provider)
        answer = tr.emit("helper_decision", target_ids=[a.target], provider=a.provider,
                         choice=a.choice, reason=a.reason, name=a.name, version=a.version, source="declared")
    elif op == "draft":
        draft = board.read()["drafts"][a.id]
        require(a.version == draft["version"], "Draft changed. Refresh find")
        tr.emit("draft_read", provider=a.id, version=a.version)
        print(draft["text"], end="")
        return
    elif op == "submit":
        answer = board.submit(json.loads(a.file.read_bytes()), a.timeout, a.resident, a.auto, a.partial)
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
