#!/usr/bin/env python3
"""Generate and check fixed Isabelle contracts. Uses only Python's standard library."""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import uuid

if __package__:
    from . import pmtrace as tr, health
else:
    import pmtrace as tr
    import health

ROOT = Path(__file__).resolve().parent
L4V = "/sel4-project/verification/l4v"
SESSION = "Refine_Proofs"


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(obj):
    return (json.dumps(obj, sort_keys=True, ensure_ascii=False) + "\n").encode()


def file_hashes(files):
    return {name: digest(data) for name, data in files.items()}


def atomic(path, obj):
    tmp = path.with_suffix("." + uuid.uuid4().hex)
    with tmp.open("xb") as f:
        f.write(encode(obj))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def theory(key):
    return "Goal_" + key


def read_file(name):
    if name == "-":
        return sys.stdin.read()
    return Path(name).read_bytes().decode()


def validate(item):
    require(item["proof"].strip(), "empty proof")
    # Conservative typo/admission guard for trusted submissions, not a sandbox.
    for field in ("proof", "aux"):
        match = re.search(r"\b(sorry|oops|axiomatization|oracle|skip_proof|Skip_Proof|quick_and_dirty|end|theory)\b",
                          item[field])
        if match:
            raise ValueError(f"forbidden token {match[0]} in {field}")


class Inventory:
    def __init__(self, synthetic=False):
        self.scope = "synthetic" if synthetic else "refine"
        path = ROOT / "synthetic/contracts.json" if synthetic else Path("/task/benchmark.json")
        self.spec = json.loads(path.read_bytes())
        self.by_id = {c["id"]: c for c in self.spec["contracts"]}
        require(len(self.by_id) == len(self.spec["contracts"]) and self.by_id and
                all(re.fullmatch(r"c[0-9]{4,}", k) for k in self.by_id), "Invalid contract IDs")
        self.home = ROOT / "state" / self.scope
        self.runs = self.home / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        self.index = self.home / "selected.json"
        self.built = self.home / "built"
        self.log = self.home / "checks.jsonl"
        with self.lock():
            binding = self.home / "benchmark.sha256"
            if not binding.exists():
                require(not self.index.exists(), "Unbound existing selection")
                atomic(binding, digest(encode(self.spec)))
            require(json.loads(binding.read_bytes()) == digest(encode(self.spec)), "Benchmark changed")

    @contextlib.contextmanager
    def lock(self):
        with (self.home / "lock").open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.recover_selection()
            yield

    def recover_selection(self):
        # Called under inventory lock. The atomic index rename is the commit point.
        pending = self.home / "selection.pending"
        if pending.exists():
            tx = json.loads(pending.read_bytes())
            actual = tr.fingerprint(self.selected())
            require(actual in (tx["before"], tx["after"]), "Unrecoverable selection journal")
            self.finish_selection(tx, actual == tx["after"])

    def finish_selection(self, tx, committed):
        if committed:
            atomic(self.home / "selection.seq", tx["selection_seq"])
        tr.emit("selection_committed" if committed else "selection_aborted", **tx)
        (self.home / "selection.pending").unlink()

    def selected(self):
        return json.loads(self.index.read_bytes()) if self.index.exists() else {}

    def publish(self, repo, entries):
        with self.lock():
            current = self.selected()
            # Additions preserve an earlier closed DAG. Replacements do not.
            compatible = all(current.get(k) == item for k, item in entries.items())
            existing = 0
            if self.built.is_symlink():
                previous = self.built.resolve().parent / "manifest.json"
                existing = len(json.loads(previous.read_bytes())["inputs"])
            if compatible and len(entries) >= existing:
                temp = self.home / (".link-" + repo.parent.name)
                temp.symlink_to(repo.relative_to(self.home))
                os.replace(temp, self.built)
                tr.emit("build_published", native_run_id=repo.parent.name,
                        selection_hash=tr.fingerprint(entries), count=len(entries))
                print(f"Built selection: {self.built}")
            else:
                tr.emit("build_skipped", native_run_id=repo.parent.name,
                        reason="incompatible" if not compatible else "smaller", count=len(entries))
                print("Selection changed during build. Kept snapshot only.")

    def event(self, row):
        with self.lock(), self.log.open("a+b") as f:
            # Discard only a torn final line after an interrupted append.
            pos = f.tell()
            while pos:
                f.seek(pos - 1)
                if f.read(1) == b"\n":
                    break
                pos -= 1
            f.truncate(pos)
            f.write(encode(row))
            f.flush()
            os.fsync(f.fileno())

    def contract(self, key):
        require(key in self.by_id, f"unknown {self.scope} contract {key}")
        return self.by_id[key]

    def render(self, key, item):
        c = self.contract(key)
        lines = ["theory " + theory(key), 'imports "' + self.spec["base_import"] + '"']
        if item:
            validate(item)
            lines.extend("  " + theory(dep) for dep in item["imports"])
        lines += ["begin", "", "(* " + key + " *)", *c["context"]]
        if item and item["aux"]:
            lines += [item["aux"], ""]
        lines += [c["statement"], item["proof"] if item else "oops"]
        if item:
            lines.append("thm " + c["name"])
        lines += ["end"] * len(c["context"]) + ["", "end", ""]
        return "\n".join(lines).encode()

    def sources(self, entries, roots):
        files, visiting, ordered = {}, set(), []

        def visit(key):
            self.contract(key)
            if key in ordered:
                return
            require(key not in visiting, f"cyclic import at {key}")
            visiting.add(key)
            item = entries.get(key)
            if item:
                for dep in item["imports"]:
                    require(dep in entries, f"missing selected dependency {dep}")
                    visit(dep)
            files[theory(key) + ".thy"] = self.render(key, item)
            ordered.append(key)
            visiting.remove(key)

        for key in roots:
            visit(key)
        require(ordered, "no selected proofs (use --full for unfilled slots)")
        header = f"session {SESSION} = Semantic_Base +\n  options [quick_and_dirty = false]\n  theories\n"
        files["ROOT"] = (header + "".join("    " + theory(k) + "\n" for k in ordered)).encode()
        return files, ordered

    def command(self, ordered):
        # Release intermediate loader results periodically. All theories stay
        # in the same process and namespace, in ROOT dependency order.
        names = [f'("{theory(k)}", Position.none)' for k in ordered]
        width = 12 if len(names) >= 80 else max(1,len(names))
        groups = ",".join("[" + ",".join(names[i:i+width]) + "]"
                          for i in range(0, len(names), width))
        ml = ('Runtime.toplevel_program (fn () => (List.app (fn group => '
              f'ignore (Thy_Info.use_theories (Options.default ()) "{SESSION}" group)) '
              f'[{groups}]; writeln "HARNESS_COMPLETE"))')
        return ["isabelle", "process", "-d", L4V, "-d", "/semantic-base",
                "-l", "Semantic_Base", "-o", "threads=2", "-o", "quick_and_dirty=false",
                "-o", "parallel_proofs=0", "-e", ml]

    def execute(self, args):
        key = getattr(args, "id", None)
        with self.lock():
            entries = self.selected()
            snapshot = tr.fingerprint(entries)
            seqfile = self.home / "selection.seq"
            revision = json.loads(seqfile.read_bytes()) if seqfile.exists() else 0
        batch = args.op == "check-batch"
        if batch:
            proposals = json.loads(read_file(args.file))
            require(isinstance(proposals, dict) and proposals, "expected nonempty proposal object")
            for k, item in proposals.items():
                self.contract(k)
                require(isinstance(item, dict) and set(item) == {"proof", "aux", "imports"}
                        and isinstance(item["proof"], str) and isinstance(item["aux"], str)
                        and isinstance(item["imports"], list)
                        and all(isinstance(dep, str) for dep in item["imports"]), "bad proposal for " + k)
            entries.update(proposals)
            roots = sorted(proposals)
        elif key:
            self.contract(key)
            if args.file:
                require(args.aux != "-" or args.file != "-", "only one input can use stdin")
                entries[key] = dict(proof=read_file(args.file), aux=read_file(args.aux) if args.aux else "",
                                    imports=list(dict.fromkeys(args.dep)))
            else:
                require(key in entries and not (args.dep or args.aux), "supply a proof file")
            roots = [key]
        else:
            roots = list(self.by_id) if args.full else sorted(entries)

        run = uuid.uuid4().hex
        os.environ["PM_NATIVE_RUN"] = run
        os.environ.setdefault("PM_EXECUTION", run)
        os.environ.setdefault("PM_ATTEMPT", run)
        work = self.runs / run
        repo = work / "repo"
        repo.mkdir(parents=True)
        diag = work / "diagnostic.log"
        start = time.monotonic()
        row = dict(run=run, scope=self.scope, benchmark_id=self.spec["benchmark_id"],
                   operation=args.op, target=key, theory=theory(key) if key else SESSION,
                   started=now(), status="running", diagnostic=str(diag), repository=str(repo),
                   argv=sys.argv[1:])
        if key:
            row.update(proof_sha256=digest(entries[key]["proof"].encode()),
                       submission_sha256=digest(encode(entries[key])))
            atomic(work / "submission.json", entries[key])
        if batch:
            row.update(targets=roots, submission_sha256=digest(encode(proposals)),
                       proof_hashes={k: digest(v["proof"].encode()) for k,v in proposals.items()})
            atomic(work / "submission.json", proposals)
        row.update(tr.identity(), target_ids=roots, selection_seq=revision, selection_hash=snapshot)
        tr.emit("native_started", operation=args.op, target_ids=roots, selection_seq=revision,
                selection_hash=snapshot, owner_at_start=tr.owners(self.home,roots), candidate=row.get("submission_sha256"), scope=self.scope)
        self.event(row)
        print(f"{run} {args.op} {key or SESSION}  {diag}", flush=True)
        status, rc = "error", None
        with diag.open("wb") as out:
            try:
                files, ordered = self.sources(entries, roots)
                for name, data in files.items():
                    (repo / name).write_bytes(data)
                hashes = file_hashes(files)
                filled = {k: entries[k] for k in ordered if k in entries}
                row.update(ids=ordered, filled=list(filled), source_sha256=digest(encode(hashes)))
                row.update(roots=roots, dependency_count=len(ordered)-len(roots),
                           aux_bytes=sum(len(v["aux"].encode()) for v in filled.values()),
                           source_bytes=sum(map(len, files.values())))
                tr.emit("context_ready", requested=ordered, target_ids=roots,
                        versions={k:tr.fingerprint(v) for k,v in filled.items()},
                        dependencies={k:v["imports"] for k,v in filled.items()},
                        aux_versions={k:digest(v["aux"].encode()) for k,v in filled.items() if v["aux"]})
                command = self.command(ordered)
                manifest = dict(files=hashes, inputs=filled, command=command)
                atomic(work / 'manifest.json', manifest)
                if args.op == "generate":
                    status = "generated"
                else:
                    if getattr(args, 'resident', False):
                        rc = resident_check(self, work, out, args.timeout, files, ordered, roots, row, manifest)
                    else:
                        rc = native(work, command, out, args.timeout, 10500 if len(ordered) >= 80 else 5600 if len(ordered) >= 30 else 3000)
                    out.flush()
                    complete, error = False, False
                    timings = {}
                    loaded = []
                    pending = None
                    with diag.open("rb") as stream:
                        for line in stream:
                            loading = re.fullmatch(rb'Loading theory "Refine_Proofs\.Goal_(c\d+)"', line.strip())
                            if loading:
                                loaded.append(loading[1].decode())
                            name = re.fullmatch(rb'### theory "Refine_Proofs\.Goal_(c\d+)"', line.strip())
                            if name:
                                pending = name[1].decode()
                            elif pending and (elapsed := re.match(rb"### (\d+(?:\.\d+)?)s elapsed", line)):
                                timings[pending] = float(elapsed[1])
                                pending = None
                            complete |= line.strip() == b"HARNESS_COMPLETE"
                            error |= line.startswith(b"***")
                    row.update(theory_seconds=timings, loaded=loaded,
                               target_seconds=sum(v for k,v in timings.items() if k in roots),
                               dependency_seconds=sum(v for k,v in timings.items() if k not in roots))
                    if rc in (137, -9, 75):
                        row["infrastructure_error"] = "memory_pressure" if rc == 75 else "checker_killed"
                    elif rc == 0 and complete and not error:
                        status = "passed"
                    elif error and rc >= 0:
                        status = "failed"
            except subprocess.TimeoutExpired:
                status = "timeout"
                out.write(b"\nTime limit exceeded\n")
            except KeyboardInterrupt:
                status = "interrupted"
            except health.ServiceLost as exc:
                row["infrastructure_error"] = "resident_lost"
                out.write((str(exc) + "\n").encode())
            except (OSError, ValueError) as exc:
                out.write((str(exc) + "\n").encode())
            finally:
                out.flush()
                os.fsync(out.fileno())
                row.update(finished=now(), seconds=round(time.monotonic()-start, 3),
                           status=status, returncode=rc)
                if 'service' in row:
                    row['request_returncode'] = row.pop('returncode')
                    row['returncode'] = None
                atomic(work / "result.json", row)
                self.event(row)
                tr.emit("native_finished", operation=args.op, status=status, seconds=row["seconds"],
                        target_ids=roots, loaded=row.get("loaded"), resident=bool(row.get("service")),
                        theory_seconds=row.get("theory_seconds"), diagnostic=str(diag),
                        returncode=rc, scope=self.scope,
                        dependency_seconds=row.get("dependency_seconds"), target_seconds=row.get("target_seconds"))
        if args.op == "build" and status == "passed":
            self.publish(repo, entries)
        print(f"{run} {status} {row['seconds']}s  {repo}")
        if status not in ("passed", "generated"):
            with diag.open("rb") as stream:
                stream.seek(max(0, diag.stat().st_size - 3000))
                print(stream.read().decode(errors="replace"), file=sys.stderr)
            return 1 if status == "failed" else 2
        return 0


@contextlib.contextmanager
def memory_budget(work, heap):
    # Serialize reservations, allowing releases without the queue lock.
    folder = work.parent.parent
    needed = {3000: 1, 5600: 2, 10500: 4}[heap]
    queued = time.monotonic()
    tr.emit("memory_queued", checker_id=work.name, units=needed, heap_mb=heap)
    with contextlib.ExitStack() as stack:
        with (folder / "memory.queue").open("a") as queue:
            fcntl.flock(queue, fcntl.LOCK_EX)
            free = [stack.enter_context((folder / f"memory.{i}").open("a")) for i in range(8)]
            while needed:
                for token in list(free):
                    try:
                        fcntl.flock(token, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    free.remove(token)
                    needed -= 1
                    if not needed:
                        break
                if needed:
                    time.sleep(2)
        tr.emit("memory_acquired", checker_id=work.name, wait_s=time.monotonic()-queued)
        try:
            yield
        finally:
            tr.emit("memory_releasing", checker_id=work.name)


def native(work, command, out, timeout, heap):
    home = work / "home"
    etc = home / ".isabelle/etc"
    etc.mkdir(parents=True)
    tmp = work / "tmp"
    tmp.mkdir()
    (etc / "settings").write_text('source /agent-home/.isabelle/etc/settings\n'
                                  f'ML_OPTIONS="--minheap {heap}"\n'
                                  'ISABELLE_TMP_PREFIX="$TMPDIR/isabelle"\n')
    env = dict(os.environ, PM_HEAP_MB=str(heap), PM_CHECKER=work.name, PM_SERVICE="resident" if work.parent.name=="services" else "cold", HOME=str(home), USER_HOME=str(home), TMPDIR=str(tmp),
               ISABELLE_TMP_PREFIX=str(tmp), L4V_ARCH="ARM")
    with memory_budget(work, heap), subprocess.Popen(command, cwd=work / "repo", env=env, stdout=out,
                          stderr=subprocess.STDOUT, start_new_session=True) as proc:
        try:
            return proc.wait(timeout=timeout or None)
        except BaseException:
            # Give the Isabelle JVM time to terminate its Poly/ML child.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
            raise


def serve(inv):
    """Keep a single gated theory loader for serialized, opt-in candidate checks."""
    with (inv.home / 'service.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        work = inv.home / 'services' / uuid.uuid4().hex
        (work / 'repo').mkdir(parents=True)
        command = inv.command([])[:-1] + [(ROOT / 'resident.ML').read_text()]
        atomic(work / 'command.json', command)
        service = inv.home / 'service.json'
        print(work, flush=True)
        atomic(service, dict(path=str(work), pid=os.getpid()))
        try:
            with (work / 'diagnostic.log').open('wb') as out:
                rc = native(work, command, out, 0, 10500)
            atomic(work / 'exit.json', dict(finished=now(), returncode=rc))
            return rc
        finally:
            service.unlink(missing_ok=True)


def resident_check(inv, work, out, timeout, files, ordered, roots, row, manifest):
    endpoint = inv.home / 'service.json'
    try:
        service = json.loads(endpoint.read_bytes())
    except FileNotFoundError:
        raise health.ServiceLost("Resident unavailable") from None
    folder = Path(service['path'])
    log = folder / 'diagnostic.log'
    staged = folder / 'repo'
    started = time.monotonic()
    def wait():
        if timeout and time.monotonic() - started > timeout:
            raise subprocess.TimeoutExpired('resident', timeout)
        try:
            if (not health.locked(inv.home/'service.lock') or (folder/'stop').exists()
                    or json.loads(endpoint.read_bytes()) != service):
                raise health.ServiceLost("Resident generation expired")
        except FileNotFoundError:
            raise health.ServiceLost("Resident stopped") from None
        time.sleep(0.25)

    tr.emit("resident_queued", checker_id=folder.name)
    with (folder / 'client.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tr.emit("resident_acquired", checker_id=folder.name, wait_s=time.monotonic()-started)
        wait()
        require(not (folder / 'pending').exists(), 'previous service request interrupted, restart service')
        while not log.exists() or log.stat().st_size == 0:
            wait()
        with log.open('rb') as trace:
            while b'RESIDENT_READY' not in trace.read(8192).splitlines():
                wait()
                trace.seek(0)
            changed = []
            for name, data in files.items():
                dest = staged / name
                if not dest.exists() or dest.read_bytes() != data:
                    changed.append(name)
                    dest.write_bytes(data)
            request = '\n'.join([work.name, ' '.join(map(theory, roots)), ' '.join(map(theory, ordered))])
            row['service'] = str(folder)
            manifest.update(service=str(folder), request=request,
                replay_command=manifest['command'], command=json.loads((folder / 'command.json').read_bytes()))
            atomic(work / 'manifest.json', manifest)
            trace.seek(0, 2)
            row['service_log_start'] = trace.tell()
            (folder / 'pending').write_text(request)
            (folder / 'new').write_text(request)
            tr.emit("resident_dispatched", checker_id=folder.name, rewritten=changed, closure=ordered)
            (folder / 'new').replace(folder / 'request')
            end = ('RESIDENT_END ' + work.name).encode()
            start = ('RESIDENT_START ' + work.name).encode()
            loading = {f'Loading theory "{SESSION}.{theory(k)}"'.encode() for k in roots}
            seen_start = complete = error = False
            while True:
                pos = trace.tell()
                line = trace.readline()
                if not line.endswith(b'\n'):
                    trace.seek(pos)
                    wait()
                    continue
                out.write(line)
                if line.strip() == start:
                    seen_start = True
                    tr.emit("resident_started", checker_id=folder.name)
                if line.strip() == end:
                    break
                if seen_start:
                    complete |= line.strip() == b'HARNESS_COMPLETE'
                    error |= line.startswith(b'***')
                    loading.discard(line.strip())
            row['service_log_end'] = trace.tell()
            (folder / 'pending').unlink()
            require(seen_start and (error or complete), 'missing service response')
            if not error:
                require(not loading, 'target was not freshly loaded')
                require(all((staged / n).read_bytes() == data for n,data in files.items()),
                        'service sources changed during check')
            return 1 if error else 0


def inspect_run(inv, args):
    require(re.fullmatch("[a-f0-9]{32}", args.run), "expected a full run ID")
    work = inv.runs / args.run
    row = json.loads((work / "result.json").read_bytes())
    if args.op == "inspect":
        print(json.dumps(row, indent=2))
    if "source_sha256" in row:
        files = {p.name: p.read_bytes() for p in (work / "repo").iterdir()}
        require(digest(encode(file_hashes(files))) == row["source_sha256"],
                "repository contents changed since run")
    if "submission_sha256" in row:
        require(digest((work / "submission.json").read_bytes()) == row["submission_sha256"],
                "submission changed since run")
    return work, row


def accept(inv, args):
    work, row = inspect_run(inv, args)
    require(row["operation"] in ("check", "check-batch") and row["status"] == "passed"
            and row["benchmark_id"] == inv.spec["benchmark_id"] and row["run"] == args.run,
            "need a successful candidate check for this benchmark")
    key = row["target"]
    item = json.loads((work / "submission.json").read_bytes())
    require(digest(encode(item)) == row["submission_sha256"], "submission changed")
    if row["operation"] == "check-batch":
        proposals = item
        require(sorted(proposals) == row["targets"], "batch targets changed")
    else:
        proposals = {key: item}
    with inv.lock():
        entries = inv.selected()
        # Replacing a provider invalidates all descendants, including diamonds.
        # Retain their exact inputs for explicit rechecks. An unchanged resubmission
        # is idempotent and does not evict any consumers.
        changed = {k for k in proposals if k in entries and entries[k] != proposals[k]}
        affected = set(changed)
        while True:
            more = {k for k, v in entries.items() if affected.intersection(v["imports"])} - affected
            if not more:
                break
            affected.update(more)
        removed = sorted(affected - proposals.keys())
        for k, candidate in proposals.items():
            require(args.replace or k not in entries or entries[k] == candidate,
                    f"{k} already selected, use --replace to change it")
            entries[k] = candidate
        files, _ = inv.sources(entries, sorted(proposals))
        hashes = file_hashes(files)
        require(digest(encode(hashes)) == row["source_sha256"],
                "generated source or dependencies changed, recheck")
        if removed:
            archive = inv.home / "invalidated"
            archive.mkdir(exist_ok=True)
            atomic(archive / (args.run + ".json"), {k: entries.pop(k) for k in removed})
        before = inv.selected()
        if entries != before:
            seq = inv.home / "selection.seq"
            tx = dict(tx_id=uuid.uuid4().hex, selection_seq=1+(json.loads(seq.read_bytes()) if seq.exists() else 0),
                      before=tr.fingerprint(before), after=tr.fingerprint(entries),
                      native_run_id=args.run, scope=inv.scope, removed=removed,
                      added=sorted(proposals.keys()-before.keys()), replaced=sorted(changed),
                      versions={k:tr.fingerprint(v) for k,v in proposals.items()})
            tx["helpers"] = {k:[dict(name=name, helper_id=k+"/"+name,
                                    aux_version=digest(v["aux"].encode())) for name in
                                    re.findall(r"(?m)^\s*(?:lemma|theorem|corollary)\s+([\w']+)",v["aux"])]
                             for k,v in proposals.items() if v["aux"]}
            atomic(inv.home / "selection.pending", tx)
            tr.emit("selection_prepared", **tx)
            if inv.built.is_symlink():
                manifest = inv.built.resolve().parent / "manifest.json"
                built = json.loads(manifest.read_bytes())["inputs"]
                if any(entries.get(k) != item for k, item in built.items()):
                    tr.emit("build_invalidating", native_run_id=manifest.parent.name, tx_id=tx["tx_id"])
                    inv.built.unlink()
            atomic(inv.index, entries)
            inv.finish_selection(tx, True)
        else:
            tr.emit("selection_unchanged", native_run_id=args.run)
    if removed:
        print("Invalidated:", *removed)
    for k in proposals:
        print(f"selected {k} from {args.run}")


def progress(inv, args):
    with inv.lock():
        entries = inv.selected()
        latest = {}
        if inv.log.exists():
            with inv.log.open("rb") as stream:
                for line in stream:
                    if line.endswith(b"\n"):
                        row = json.loads(line)
                        latest[row["run"]] = row
    checked = {}
    for row in latest.values():
        if row["status"] != "passed":
            continue
        targets = row["filled"]
        if all(k in entries for k in targets):
            files, _ = inv.sources(entries, row["ids"])
            if digest(encode(file_hashes(files))) == row["source_sha256"]:
                checked.update(dict.fromkeys(targets, row["run"]))
    print(f"{inv.scope}: {len(checked)} checked, {len(entries)} selected, {len(inv.by_id)} total")
    if inv.built.is_symlink():
        print("Built repository", inv.built.resolve())
    for key in sorted(entries):
        print(key, inv.contract(key)["name"], checked.get(key, "needs recheck"))
    print("Recent runs")
    for row in list(latest.values())[-args.limit:] if args.limit else []:
        print(row["run"], row["operation"], row["target"] or SESSION, row["status"],
              row.get("seconds", "-"), row.get("proof_sha256", "")[:12])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--synthetic", action="store_true", help="use isolated smoke-test inventory")
    sub = p.add_subparsers(dest="op", required=True)
    sub.add_parser("list", help="list contract IDs and names")
    sub.add_parser("inspect", help="show result and verify snapshot hashes").add_argument("run")
    sub.add_parser("show", help="show the fixed contract and selected proof").add_argument("id")
    sub.add_parser("status", help="checked selections and recent runs").add_argument("--limit", type=int, default=10)
    a = sub.add_parser("accept", help="select a successful check by run ID")
    a.add_argument("run")
    a.add_argument("--replace", action="store_true")
    c = sub.add_parser("check", help="check a proof body or recheck a selection")
    c.add_argument("id")
    c.add_argument("file", nargs="?", help="UTF-8 proof body or - for stdin")
    c.add_argument("--aux", help="local helper declarations file")
    c.add_argument("--dep", action="append", default=[], help="selected ID to import (repeatable)")
    batch = sub.add_parser("check-batch", help="check an ID to submission JSON map together")
    batch.add_argument("file", help="JSON file or - for stdin")
    b = sub.add_parser("build", help="generate and verify repository with Isabelle")
    g = sub.add_parser("generate", help="emit a repository without checking")
    for cmd in (b, g):
        cmd.add_argument("--full", action="store_true", help="include unfilled contracts with oops")
    for cmd in (c, b, batch):
        cmd.add_argument("--timeout", type=int, default=0, help="native wall seconds, 0 unlimited")
    for cmd in (c, batch):
        cmd.add_argument('--resident', action='store_true', help='reuse unchanged imports in a running refine serve process')
    sub.add_parser('serve', help='run one persistent gated candidate checker')
    args = p.parse_args()
    if os.getenv("PM_CHECKER_POLICY") == "fixed-cold":
        require(args.op != "serve" and not getattr(args, "resident", False), "Cold checks only")
    inv = Inventory(args.synthetic)
    if args.op == 'serve':
        for attempt in range(3):
            code = serve(inv)
            if code not in (137, -9) or attempt == 2:
                return code
            tr.emit("service_restart", service="resident", returncode=code, retry=attempt+1)
            time.sleep(2**attempt)
    if args.op == "list":
        for key, contract in inv.by_id.items():
            print(key, contract["name"])
    elif args.op == "show":
        print(inv.render(args.id, inv.selected().get(args.id)).decode(), end="")
    elif args.op == "accept":
        accept(inv, args)
    elif args.op == "inspect":
        inspect_run(inv, args)
    elif args.op == "status":
        progress(inv, args)
    else:
        return inv.execute(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError) as exc:
        print(f"refine: {exc}", file=sys.stderr)
        sys.exit(2)
