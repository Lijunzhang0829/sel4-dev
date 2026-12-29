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
    from . import pmtrace as tr, health, routing, heaps, schedule
else:
    import pmtrace as tr
    import health
    import routing
    import heaps
    import schedule

ROOT = Path(__file__).resolve().parent
L4V = "/sel4-project/verification/l4v"
SESSION = "Refine_Proofs"


# Thy_Info adds the import chain on indirect loads. This marker is telemetry,
# never a replacement for the exact root / verification markers below.
LOADING = re.compile(rb'Loading theory "Refine_Proofs\.Goal_(c\d+)"( \(required by [^\r\n]+\))?')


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


def command_budget(operation, timeout):
    """Hard wall time still covers the whole job, including non-proof work."""
    if operation not in ('check', 'check-batch') or os.getenv('PM_AGENT') == 'reconstruction':
        return 0
    budget = int(os.getenv('PM_COMMAND_TIMEOUT', '90'))
    require(0 <= budget <= 2147483647, 'Invalid PM_COMMAND_TIMEOUT')
    return min(budget, timeout) if timeout else budget


def command_timeout(line, run, roots):
    match = re.fullmatch(rb'PM_COMMAND_TIMEOUT ([a-f0-9]+) (Goal_c\d+|Library_[a-f0-9]{64}) (\S+) (\d+) (\d+(?:\.\d+)?)',
                         line.strip())
    if match and match[1].decode() == run:
        name = match[2].decode()
        if name.startswith('Goal_') and name[5:] not in roots:
            return None
        return dict(target=name[5:] if name.startswith('Goal_') else None, theory=name,
                    command=match[3].decode(errors='replace'), line=int(match[4]), seconds=float(match[5]))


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


def library_name(lib):
    require(isinstance(lib,dict) and set(lib)=={"aux","imports","arch"} and
            isinstance(lib["arch"],bool) and isinstance(lib["aux"],str) and
            isinstance(lib["imports"],list) and all(isinstance(k,str) for k in lib["imports"]),
            "Expected a library with aux, imports and arch")
    validate(dict(aux=lib["aux"],proof="by simp"))
    require(re.search(r"(?m)^\s*(lemma|theorem|corollary)\s+",lib["aux"]), "Expected a named lemma")
    require(not re.search(r"\[\s*(simp|intro|elim|dest)\b",lib["aux"]), "Use local automation rules")
    return "Library_"+tr.fingerprint(lib)


def libraries(item):
    libs = item.get("libraries", [])
    require(isinstance(libs,list), "Expected libraries array")
    result = {}
    for lib in libs:
        name = library_name(lib)
        require(set(lib["imports"]) <= set(item["imports"]), "Declare library prerequisites in imports")
        result[name] = lib
    return result


def verified_subset(work, row, inputs):
    """Validate a per-run ML receipt against fresh loads and the import DAG."""
    run = row["run"]
    marker = work / ("verified-" + run)
    require(row["operation"] == "check-batch" and row.get("allow_partial")
            and row.get("request_returncode", row.get("returncode")) == 0
            and not row.get("infrastructure_error") and marker.is_file() and not marker.is_symlink(),
            "missing successful subset check")
    names = marker.read_text().splitlines()
    roots = set(row["targets"])
    by_name = {theory(k): k for k in roots}
    good = sorted({by_name[n] for n in names if n in by_name})
    require(names == list(map(theory, good)) and 0 < len(good) < len(roots)
            and set(good) <= set(row["loaded"]), "invalid or stale subset")
    timed_out = {detail['theory'] for detail in row.get('command_timeouts', [])}
    pending, seen = list(good), set()
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        require(key in inputs and (key not in roots or key in good),
                "subset depends on an unverified target")
        seen.add(key)
        pending.extend(inputs[key]["imports"])
        require(theory(key) not in timed_out and not timed_out.intersection(libraries(inputs[key])),
                "subset contains a timed-out proof")
    return good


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
            if schedule.remaining() <= 0:
                tr.emit('build_skipped',native_run_id=repo.parent.name,reason='deadline',count=len(entries))
                return
            if compatible and len(entries) >= existing:
                temp = self.home / (".link-" + repo.parent.name)
                temp.symlink_to(repo.relative_to(self.home))
                os.replace(temp, self.built)
                atomic(self.home/'published-clock.json', dict(run=repo.parent.name,
                       active_elapsed=schedule.elapsed(), targets=len(entries)))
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
            lines.extend("  "+name for name in libraries(item))
        lines += ["begin", "", "(* " + key + " *)", *c["context"]]
        if item and item["aux"]:
            lines += [item["aux"], ""]
        lines += [c["statement"], item["proof"] if item else "oops"]
        if item:
            lines.append("thm " + c["name"])
        lines += ["end"] * len(c["context"]) + ["", "end", ""]
        return "\n".join(lines).encode()

    def dependency_order(self, entries, roots):
        visiting, ordered = set(), []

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
            ordered.append(key)
            visiting.remove(key)

        for key in roots:
            visit(key)
        require(ordered, "no selected proofs (use --full for unfilled slots)")
        return ordered

    def sources(self, entries, roots):
        ordered = self.dependency_order(entries, roots)
        return self.render_sources(entries, ordered), ordered

    def render_sources(self, entries, ordered):
        files = {}
        for key in ordered:
            item = entries.get(key)
            if item:
                for name,lib in libraries(item).items():
                    lines = ["theory "+name, 'imports "' + self.spec["base_import"] + '"']
                    lines += ["  "+theory(dep) for dep in lib["imports"]]
                    lines += ["begin"]
                    if lib["arch"]:
                        lines += ["context begin interpretation Arch ."]
                    lines += [lib["aux"]] + ["end"]*(1+int(lib["arch"])) + [""]
                    files[name+".thy"] = "\n".join(lines).encode()
            files[theory(key) + ".thy"] = self.render(key, item)
        header = f"session {SESSION} = Semantic_Base +\n  options [quick_and_dirty = false]\n  theories\n"
        files["ROOT"] = (header + "".join("    " + name[:-4] + "\n" for name in files)).encode()
        return files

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
        # Shared lock tracks direct checks as well as board-owned jobs.
        with (self.home/'inflight.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_SH)
            if args.op!='generate':
                require(not health.paused(), 'Model paused')
            return self._execute(args)

    def _execute(self, args):
        key = getattr(args, "id", None)
        with self.lock():
            entries = self.selected()
            snapshot = tr.fingerprint(entries)
            seqfile = self.home / "selection.seq"
            revision = json.loads(seqfile.read_bytes()) if seqfile.exists() else 0
        if args.op == 'build':
            require(snapshot == getattr(self,'admitted_selection',snapshot), 'Selection changed, retry build')
        batch = args.op == "check-batch"
        partial = batch and getattr(args, "partial", False)
        save_recovery = (args.op=='build' and not args.full and bool(entries)
                         and (getattr(args,'save_recovery',False) or (os.getenv('PM_RECOVERY_HEAP','1')=='1' and self.scope=='refine'
                              and len(entries)<len(self.by_id))))
        if batch:
            proposals = json.loads(read_file(args.file))
            require(isinstance(proposals, dict) and proposals, "expected nonempty proposal object")
            for k, item in proposals.items():
                self.contract(k)
                require(isinstance(item, dict) and set(item)-{"libraries"} == {"proof", "aux", "imports"}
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
                if args.library:
                    entries[key]["libraries"] = [json.loads(path.read_bytes()) for path in args.library]
            else:
                require(key in entries and not (args.dep or args.aux or args.library), "supply a proof file")
            roots = [key]
        elif args.op == "checkpoint":
            roots = sorted(set(args.providers))
            require(all(k in entries for k in roots), "Only selected providers may be checkpointed")
        else:
            roots = list(self.by_id) if args.full else sorted(entries)

        run = uuid.uuid4().hex
        os.environ["PM_NATIVE_RUN"] = run
        os.environ.setdefault("PM_EXECUTION", run)
        os.environ.setdefault("PM_ATTEMPT", run)
        work = self.runs / run
        repo = work / "repo"
        work.mkdir(parents=True)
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
            row.update(targets=roots, allow_partial=partial, submission_sha256=digest(encode(proposals)),
                       proof_hashes={k: digest(v["proof"].encode()) for k,v in proposals.items()})
            atomic(work / "submission.json", proposals)
        row.update(tr.identity(), target_ids=roots, selection_seq=revision, selection_hash=snapshot)
        tr.emit("native_started", operation=args.op, target_ids=roots, selection_seq=revision,
                selection_hash=snapshot, owner_at_start=tr.owners(self.home,roots), candidate=row.get("submission_sha256"), scope=self.scope)
        self.event(row)
        print(f"{run} {args.op} {key or SESSION}  {diag}", flush=True)
        status, rc = "error", None
        with diag.open("wb") as out, contextlib.ExitStack() as locks:
            acquired = None
            timeout = args.timeout if args.op == "checkpoint" else None
            try:
                if args.op == "checkpoint":
                    locks.enter_context(heaps.builder(self.home/"heap-build.lock", start + timeout))
                    acquired = time.monotonic()
                ordered = self.dependency_order(entries, roots)
                auto = getattr(args, 'auto', False)
                choice = None
                if auto or getattr(args, 'resident', False):
                    versions = routing.versions(ordered, entries)
                    # Take the routing lease before rendering or persisting any Theory.
                    choice = locks.enter_context(routing.route(self.home, versions, roots, args.timeout, auto))
                    if os.getenv('PM_JOB'):
                        with self.lock():
                            current = self.selected()
                        if any(current.get(k) != entries[k] for k in ordered if k not in roots):
                            raise health.CapacityWait('selection_changed')
                files = self.render_sources(entries, ordered)
                repo.mkdir()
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
                budget = command_budget(args.op, getattr(args, 'timeout', 0))
                row.update(command_timeout_s=budget, command_timeouts=[])
                if partial or budget:
                    width = 12 if len(ordered) >= 80 else len(ordered)
                    command[-1] = ("Runtime.toplevel_program (fn () => let " +
                        (ROOT / "batch.ML").read_text() +
                        f'in check_batch "{run}" {str(partial).lower()} {budget} {width} ' +
                        json.dumps(list(map(theory, roots))) + " " +
                        json.dumps(list(map(theory, ordered))) + " end)")
                if save_recovery:
                    # Serialize retention with checkpoint creation. Never wait for a
                    # busy builder or reject a proof because the optional cache is off.
                    try:
                        limits = heaps.policy(int(os.getenv('PM_HEAP_MIN_REUSE','3')))
                        locks.enter_context(heaps.builder(self.home/'heap-build.lock',time.monotonic()+.1))
                        recovery_platform = platform_id()
                    except (TimeoutError,ValueError,OSError) as exc:
                        tr.emit('recovery_heap_skipped',reason=str(exc))
                        save_recovery = False
                if args.op == "checkpoint" or save_recovery:
                    image = work/"heap"/(recovery_platform if save_recovery else platform_id())/"PM_Warm"
                    image.parent.mkdir(parents=True)
                    (work/"heap"/"ROOT").write_text("session PM_Warm = Semantic_Base +\n")
                    save = "ML_Heap.save_child " + json.dumps(str(image))
                    if save_recovery:
                        save = ('(('+save+'; writeln "RECOVERY_SAVED") handle _ => '
                                'writeln "RECOVERY_UNAVAILABLE")')
                    command.extend(["-e",save])
                manifest = dict(files=hashes, inputs=filled, command=command)
                atomic(work / 'manifest.json', manifest)
                if args.op == "generate":
                    status = "generated"
                else:
                    if choice:
                        rc = resident_check(self, work, out, args.timeout, files, ordered, roots, row, manifest, choice, versions)
                    else:
                        remaining = args.timeout
                        if args.op == "checkpoint":
                            remaining = start + timeout - time.monotonic()
                            if remaining <= 0:
                                raise subprocess.TimeoutExpired(command, timeout)
                        rc = native(work, command, out, remaining, 10500 if len(ordered) >= 80 else 5600 if len(ordered) >= 30 else 3000)
                    out.flush()
                    complete, error, saved = False, False, False
                    timings = {}
                    loaded = []
                    pending = None
                    with diag.open("rb") as stream:
                        for line in stream:
                            if line.startswith(b'PM_COMMAND_TIMEOUT '):
                                detail = command_timeout(line, run, roots)
                                if detail:
                                    row['command_timeouts'].append(detail)
                            loading = LOADING.fullmatch(line.strip())
                            # Partial acceptance still requires an explicit root load.
                            if loading and (not loading[2] or loading[1].decode() not in roots):
                                loaded.append(loading[1].decode())
                            name = re.fullmatch(rb'### theory "Refine_Proofs\.Goal_(c\d+)"', line.strip())
                            if name:
                                pending = name[1].decode()
                            elif pending and (elapsed := re.match(rb"### (\d+(?:\.\d+)?)s elapsed", line)):
                                timings[pending] = float(elapsed[1])
                                pending = None
                            saved |= line.strip() == b"RECOVERY_SAVED"
                            complete |= line.strip() == b"HARNESS_COMPLETE"
                            error |= line.startswith(b"***")
                    row.update(theory_seconds=timings, loaded=loaded,
                               target_seconds=sum(v for k,v in timings.items() if k in roots),
                               dependency_seconds=sum(v for k,v in timings.items() if k not in roots))
                    if rc in (137, -9, 75):
                        row["infrastructure_error"] = "memory_pressure" if rc == 75 else "checker_killed"
                    elif rc == 0 and complete and not error and not row['command_timeouts']:
                        if args.op == "checkpoint":
                            row["heap_sha256"] = sha_file(image)
                            row["parent_identity"] = parent_identity()
                            row.update(heap_bytes=image.stat().st_size, expected_reuse=args.expected_reuse)
                        status = "passed"
                    elif partial and rc == 0 and error and not complete and (work / ("verified-" + run)).exists():
                        good = verified_subset(work, row | {"returncode": rc}, filled)
                        subset, ids = self.sources(filled, good)
                        require(all(files[n] == data for n, data in subset.items() if n != "ROOT"),
                                "subset sources differ from batch")
                        row.update(verified=good, unverified=sorted(set(roots)-set(good)),
                                   subset_ids=ids, subset_sha256=digest(encode(file_hashes(subset))))
                        status = "partial"
                    elif row['command_timeouts']:
                        status = "timeout"
                    elif error and rc >= 0:
                        status = "failed"
            except (subprocess.TimeoutExpired, TimeoutError):
                status = "timeout"
                row['timeout_stage'] = 'resident' if 'service' in row else 'wall'
                out.write(b"\nTime limit exceeded\n")
                out.flush()
                with diag.open("rb") as stream:
                    row['command_timeouts'] = [event for line in stream
                        if line.startswith(b'PM_COMMAND_TIMEOUT ')
                        and (event := command_timeout(line, run, roots))]
            except KeyboardInterrupt:
                status = "interrupted"
            except health.CapacityWait as exc:
                row.update(infrastructure_error="capacity_wait", wait_reason=str(exc),
                           sources_prepared='source_sha256' in row)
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
                if row.get('command_timeouts') and 'timeout_stage' not in row:
                    row['timeout_stage'] = 'command'
                if 'service' in row:
                    row['request_returncode'] = row.pop('returncode')
                    row['returncode'] = None
                if args.op == "checkpoint":
                    def publish_checkpoint():
                        finished = time.monotonic()
                        row.update(queue_s=round((acquired or finished)-start, 3),
                                   execution_s=round(finished-(acquired or finished), 3),
                                   total_s=round(finished-start, 3))
                        row["seconds"] = row["total_s"]
                        row["finished"] = now()
                        atomic(work/"result.json", row)

                    if status == "passed":
                        try:
                            heaps.retain(image, args.heap_limits, publish_checkpoint)
                        except (ValueError, OSError) as exc:
                            if (work/"result.json").exists():
                                # A committed checkpoint survives a failed eviction.
                                tr.emit("heap_cleanup_pending", checkpoint_id=run, error=str(exc))
                            else:
                                status = row["status"] = "error"
                                out.write((str(exc) + "\n").encode())
                    if status != "passed":
                        for partial in (work/"heap").glob("*/PM_Warm"):
                            partial.unlink()
                        publish_checkpoint()
                    tr.emit("heap_build", checkpoint_id=run, build_s=row["total_s"],
                            queue_s=row["queue_s"], execution_s=row["execution_s"], total_s=row["total_s"],
                            heap_bytes=row.get("heap_bytes"), status=status,
                            expected_reuse=args.expected_reuse, limits=args.heap_limits)
                else:
                    atomic(work / "result.json", row)
                if save_recovery and status=='passed' and saved:
                    try:
                        receipt = dict(run=run,source_sha256=row['source_sha256'],
                                       heap_sha256=sha_file(image),parent_identity=parent_identity(),
                                       heap_bytes=image.stat().st_size)
                        heaps.retain(image,limits,lambda: atomic(work/'recovery.json',receipt))
                        tr.emit('recovery_heap_saved',**receipt)
                    except (ValueError,OSError) as exc:
                        tr.emit('recovery_heap_skipped',reason=str(exc))
                if save_recovery and not (work/'recovery.json').is_file():
                    for unused in (work/'heap').glob('*/PM_Warm'):
                        unused.unlink(missing_ok=True)
                self.event(row)
                tr.emit("native_finished", operation=args.op, status=status, seconds=row["seconds"],
                        infrastructure_error=row.get("infrastructure_error"), wait_reason=row.get("wait_reason"),
                        sources_prepared='source_sha256' in row,
                        timeout_stage=row.get('timeout_stage'), command_timeout_s=row.get('command_timeout_s'),
                        command_timeouts=row.get('command_timeouts', []),
                        target_ids=roots, verified=row.get("verified"), unverified=row.get("unverified"),
                        subset_sha256=row.get("subset_sha256"), loaded=row.get("loaded"),
                        resident=bool(row.get("service")),
                        theory_seconds=row.get("theory_seconds"), diagnostic=str(diag),
                        returncode=rc, scope=self.scope,
                        dependency_seconds=row.get("dependency_seconds"), target_seconds=row.get("target_seconds"))
        if args.op in ('check','check-batch') and 'loaded' in row:
            actual = sorted(set(row['loaded'])-set(roots))
            versions = routing.versions(ordered,filled)
            sample = dict(run=run, active_elapsed=schedule.elapsed(),
                          generation=Path(row.get('service') or run).name,
                          requested=versions, roots=roots, loaded=actual,
                          seconds=row.get('theory_seconds',{}), status=status, failure=row.get('infrastructure_error'))
            tr.emit('reload_sample', **sample)
            if actual:
                with self.lock():
                    history = self.home/'reload-observations.json'
                    recent = routing.load(history).get('recent', [])[-63:]
                    atomic(history, dict(recent=recent+[sample]))
        if batch and row.get("loaded") and health.locked(self.home/"manager.lock"):
            observed = set(row["loaded"])-set(roots)
            if len(observed)>=30:
                with self.lock():
                    history = self.home/"reloads.json"
                    try:
                        recent = routing.load(history).get("recent", [])[-11:]
                    except (ValueError, AttributeError, TypeError):
                        recent = []
                    current = routing.versions(ordered,filled)
                    recent.append({k:current[k] for k in observed if k in current})
                    atomic(history,dict(recent=recent))
        if args.op == "build" and status == "passed":
            self.publish(repo, entries)
        print(f"{run} {status} {row['seconds']}s  {repo}")
        if status not in ("passed", "generated"):
            with diag.open("rb") as stream:
                stream.seek(max(0, diag.stat().st_size - 3000))
                print(stream.read().decode(errors="replace"), file=sys.stderr)
            if status == "partial":
                print("Verified:", *row["verified"])
                print("Unverified:", *row["unverified"])
                return 3
            return 1 if status == "failed" else 2
        return 0


@contextlib.contextmanager
def _resident_children():
    """Keep orphaned Isabelle descendants under their dedicated serve process."""
    import ctypes

    # bash_process starts a separate session for Poly/ML. A signal to the
    # gate's process group alone can leave that session (and a slot) alive.
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    set_subreaper, get_subreaper = 36, 37
    previous = ctypes.c_int()
    children = Path('/proc/thread-self/children')
    prior = set(children.read_text().split())
    if (prctl(get_subreaper, ctypes.byref(previous), 0, 0, 0) or
            prctl(set_subreaper, 1, 0, 0, 0)):
        raise OSError(ctypes.get_errno(), 'Cannot supervise resident descendants')
    try:
        yield
    finally:
        try:
            # The gate has exited. Reparenting exposes the next layer even
            # when the JVM exits before its independently running ML child.
            deadline = time.monotonic() + 3
            while remaining := set(children.read_text().split()) - prior:
                if time.monotonic() >= deadline:
                    raise TimeoutError('Resident descendants did not exit')
                for pid in map(int, remaining):
                    # waitpid confirms parentage. A live child retains its PID
                    # until this single-threaded parent reaps it.
                    with contextlib.suppress(ChildProcessError, ProcessLookupError):
                        if not os.waitpid(pid, os.WNOHANG)[0]:
                            os.kill(pid, signal.SIGKILL)
                time.sleep(.025)
        finally:
            prctl(set_subreaper, previous.value, 0, 0, 0)


def _run_resident(work, publish_ready, command, **options):
    stop = work / 'stop'
    with _resident_children():
        # Popen.__exit__ waits without a timeout, including on cleanup errors.
        proc = subprocess.Popen(command, **options)
        try:
            with (work/'diagnostic.log').open('rb') as stream:
                deadline = time.monotonic() + 300
                while proc.poll() is None and not stop.exists():
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Resident startup timed out')
                    pos = stream.tell()
                    line = stream.readline()
                    if not line.endswith(b'\n'):
                        stream.seek(pos)
                        time.sleep(.1)
                    elif line.strip() == b'RESIDENT_READY':
                        publish_ready()
                        break
            while proc.poll() is None and not stop.exists():
                time.sleep(.2)
            # Idle ML observes stop in its own loop. A busy proof may never
            # return there, so only allow a short cooperative shutdown.
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
        finally:
            if proc.poll() is None:
                proc.terminate()  # native-gate forwards TERM to the JVM
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        return proc.returncode


def native(work, command, out, timeout, heap, publish_ready=None):
    home = work / "home"
    etc = home / ".isabelle/etc"
    etc.mkdir(parents=True)
    tmp = work / "tmp"
    tmp.mkdir()
    (etc / "settings").write_text('source /agent-home/.isabelle/etc/settings\n'
                                  f'ML_OPTIONS="--minheap {heap}"\n'
                                  'ISABELLE_TMP_PREFIX="$TMPDIR/isabelle"\n')
    if (work/"heap.json").exists():
        heap_dir = Path(json.loads((work/"heap.json").read_bytes()))
        target = home/".isabelle/heaps"/platform_id()
        target.mkdir(parents=True)
        (target/"PM_Warm").symlink_to(heap_dir/platform_id()/"PM_Warm")
    env = dict(os.environ, PM_HEAP_MB=str(heap), PM_CHECKER=work.name, PM_SERVICE="resident" if work.parent.name=="services" else "cold", HOME=str(home), USER_HOME=str(home), TMPDIR=str(tmp),
               ISABELLE_TMP_PREFIX=str(tmp), L4V_ARCH="ARM")
    marker = work/"admitted"
    separate_wait = bool(timeout and env["PM_SERVICE"]=="cold" and os.getenv("PM_JOB")
                         and Path("/run/native-gate/capacity").exists())
    if separate_wait:
        env["PM_ADMISSION_MARKER"] = str(marker)
    options = dict(cwd=work / "repo", env=env, stdout=out,
                   stderr=subprocess.STDOUT, start_new_session=True)
    if publish_ready:
        return _run_resident(work, publish_ready, command, **options)
    with subprocess.Popen(command, **options) as proc:
        try:
            if separate_wait:
                # Gate normally denies after 30s. Bound a broken wrapper separately.
                gate_deadline = time.monotonic()+60
                while not marker.exists() and proc.poll() is None:
                    if time.monotonic() >= gate_deadline:
                        raise TimeoutError("Native gate unresponsive")
                    time.sleep(.05)
                if marker.exists():
                    timeout = max(.001, float(marker.read_text())+timeout-time.monotonic())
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


def sha_file(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1048576), b""):
            h.update(block)
    return h.hexdigest()


def platform_id():
    platforms = [p.parent.name for p in Path("/parent-heaps").glob("*/Semantic_Base")]
    require(len(platforms)==1 and re.fullmatch("[A-Za-z0-9._-]+",platforms[0]), "Ambiguous parent heaps")
    return platforms[0]


def parent_identity():
    parent = Path("/parent-heaps")/platform_id()
    return tr.fingerprint([os.environ.get("PM_IMAGE_DIGEST"),sha_file(Path("/workspace/verification/isabelle/bin/isabelle")),
                           {p.name:sha_file(p) for p in parent.iterdir() if p.is_file() and not p.suffix}])


def checkpoint(inv, run):
    require(re.fullmatch("[a-f0-9]{32}",run), "Invalid checkpoint ID")
    work = inv.runs/run
    receipt = json.loads((work/"result.json").read_bytes())
    require(receipt["operation"] in ('build','checkpoint') and receipt["status"]=="passed"
            and receipt["returncode"]==0 and receipt["run"]==run
            and receipt["benchmark_id"]==inv.spec["benchmark_id"], "Checkpoint did not pass")
    cache = receipt
    if receipt['operation']=='build':
        cache = json.loads((work/'recovery.json').read_bytes())
        require(cache['run']==run and cache['source_sha256']==receipt['source_sha256'],
                'Unbound recovery heap')
    entries = inv.selected()
    files, ordered = inv.sources(entries, receipt["roots"])
    require(digest(encode(file_hashes(files)))==receipt["source_sha256"], "Stale checkpoint inputs")
    folder = work/"heap"
    image = folder/platform_id()/'PM_Warm'
    require(not image.is_symlink() or heaps.local_object(image,cache['heap_sha256']),
            'Invalid local heap reference')
    require((folder/"ROOT").read_text()=="session PM_Warm = Semantic_Base +\n"
            and cache["parent_identity"]==parent_identity()
            and sha_file(image)==cache["heap_sha256"], "Checkpoint identity mismatch")
    tr.emit('heap_verified',checkpoint_id=run,heap_sha256=cache['heap_sha256'],
            storage='local_object' if image.is_symlink() else 'run',heap_bytes=image.stat().st_size)
    return folder, routing.versions(ordered,entries)


def serve(inv, lane, warm):
    service = routing.endpoint(inv.home, lane)
    with service.with_suffix('.lock').open('a') as lock, (
            heaps.lease(inv.runs, warm) if warm else contextlib.nullcontext()):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        work = inv.home / 'services' / uuid.uuid4().hex
        (work / 'repo').mkdir(parents=True)
        ml = (ROOT / "resident.ML").read_text().replace("(* BATCH_CHECK *)", (ROOT / "batch.ML").read_text())
        command = inv.command([])[:-1] + [ml]
        pinned = {}
        if warm:
            heap,pinned = checkpoint(inv,warm)
            command[command.index("Semantic_Base")] = "PM_Warm"
            command[2:2] = ["-d",str(heap)]
            entries = inv.selected()
            names = {theory(k) for k in pinned}
            names.update(n for k in pinned for n in libraries(entries[k]))
            expected = json.dumps(['Refine_Proofs.'+n for n in sorted(names)])
            command[-1] = ('(List.app (ignore o Thy_Info.get_theory) '+expected+'; '+ml+')')
            atomic(work/"cost.json",dict(versions=pinned,parents={k:entries[k]["imports"] for k in pinned}))
            atomic(work/"heap.json",str(heap))
        atomic(work / 'command.json', command)
        print(work, flush=True)
        def publish_ready():
            atomic(service, dict(path=str(work), pid=os.getpid(), lane=lane, pinned=pinned, checkpoint=warm))
            schedule.notify(inv.home,'resident')
            tr.emit("resident_ready", checker_id=work.name, lane=lane, checkpoint_id=warm)
        rc = None
        try:
            with (work / 'diagnostic.log').open('wb') as out:
                rc = native(work, command, out, 0, 10500, publish_ready)
        finally:
            stopped = (work / 'stop').exists()
            service.unlink(missing_ok=True)
            atomic(work / 'exit.json', dict(finished=now(), returncode=rc,
                                            stop_requested=stopped))
            if rc == -signal.SIGKILL:
                # A killed gate cannot post its own capacity notification.
                schedule.notify(inv.home, 'gate')
        # A deliberate drain must not trigger the CLI's OOM restart.
        return 0 if stopped else rc


def resident_check(inv, work, out, timeout, files, ordered, roots, row, manifest, choice, versions):
    endpoint,service,folder,state,started = choice
    log = folder / 'diagnostic.log'
    staged = folder / 'repo'
    def deadline():
        if timeout and time.monotonic() - started > timeout:
            # Still holding this generation's client lease. Fence it before
            # another client can see the abandoned pending request.
            (folder/'stop').touch()
            tr.emit("resident_timeout", checker_id=folder.name, target_ids=roots,
                    timeout_s=timeout)
            raise subprocess.TimeoutExpired('resident', timeout)

    def wait(delay=.25):
        deadline()
        try:
            if (not health.locked(endpoint.with_suffix('.lock')) or (folder/'stop').exists()
                    or json.loads(endpoint.read_bytes()) != service):
                raise health.ServiceLost("Resident generation expired")
        except FileNotFoundError:
            raise health.ServiceLost("Resident stopped") from None
        if delay:
            time.sleep(delay)

    tr.emit("resident_acquired", checker_id=folder.name, wait_s=time.monotonic()-started)
    started = time.monotonic()
    wait(0)
    require(not (folder / 'pending').exists(), 'previous service request interrupted, restart service')
    while not log.exists() or log.stat().st_size == 0:
        wait()
    with log.open('rb') as trace:
        # Publication is gated by RESIDENT_READY, including long heap startup logs.
        changed = []
        for name, data in files.items():
            dest = staged / name
            if not dest.exists() or dest.read_bytes() != data:
                changed.append(name)
                dest.write_bytes(data)
        policy = "partial" if row.get("allow_partial") else "atomic"
        request = "\n".join([work.name, ' '.join(map(theory, roots)), ' '.join(map(theory, ordered)),
                             policy, str(row.get('command_timeout_s', 0))])
        row['service'] = str(folder)
        manifest.update(service=str(folder), request=request,
            replay_command=manifest['command'], command=json.loads((folder / 'command.json').read_bytes()))
        atomic(work / 'manifest.json', manifest)
        trace.seek(0, 2)
        row['service_log_start'] = trace.tell()
        estimate = routing.prediction(state,versions,roots,time.time())
        state['until'] = time.time()+estimate['load_s']+sum(state.get('seconds',{}).get(k,15) for k in roots)
        atomic(folder/'cost.json',state)
        (folder / 'pending').write_text(request)
        (folder / 'new').write_text(request)
        tr.emit("resident_dispatched", checker_id=folder.name, rewritten=changed, closure=ordered)
        (folder / 'new').replace(folder / 'request')
        end = ('RESIDENT_END ' + work.name).encode()
        start = ('RESIDENT_START ' + work.name).encode()
        loading = {f'Loading theory "{SESSION}.{theory(k)}"'.encode() for k in roots}
        seen_start = complete = error = False
        observed = []
        timing = None
        while True:
            deadline()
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
                match = LOADING.fullmatch(line.strip())
                if match:
                    observed.append(match[1].decode())
                match = re.fullmatch(rb'### theory "Refine_Proofs\.Goal_(c\d+)"',line.strip())
                if match:
                    timing = match[1].decode()
                elif timing and (elapsed := re.match(rb"### (\d+(?:\.\d+)?)s elapsed", line)):
                    state.setdefault('seconds',{})[timing] = float(elapsed[1])
                    timing = None
        row['service_log_end'] = trace.tell()
        (folder / 'pending').unlink()
        require(seen_start and (error or complete), 'missing service response')
        marker = folder / ("verified-" + work.name)
        partial = error and policy == "partial" and marker.is_file()
        if not error or partial:
            if partial:
                require(not marker.is_symlink(), "unexpected subset link")
                marker.replace(work / marker.name)
            else:
                require(not loading, 'target was not freshly loaded')
            require(all((staged / n).read_bytes() == data for n,data in files.items()),
                    'service sources changed during check')
        if not error and complete and service.get('checkpoint'):
            reused = {k for k, v in service['pinned'].items() if versions.get(k) == v}
            reused.difference_update(roots, observed)
            if reused:
                row.update(checkpoint_id=service['checkpoint'], heap_reused=sorted(reused))
                heaps.hit(inv.runs/service['checkpoint'], folder.name, reused, atomic)
        state.pop('until',None)
        routing.update(state,versions,roots,{k:v["imports"] for k,v in manifest["inputs"].items()},
                       observed,not error)
        atomic(folder/'cost.json',state)
        tr.emit('context_cost', checker_id=folder.name, target_ids=roots,
                loaded_dependencies=sorted(set(observed)-set(roots)),
                predicted_missing=estimate['misses'], failed=error)
        return 1 if error and not partial else 0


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
    partial = row["status"] == "partial" and getattr(args, "partial", False)
    require(row["operation"] in ("check", "check-batch") and (row["status"] == "passed" or partial)
            and row["benchmark_id"] == inv.spec["benchmark_id"] and row["run"] == args.run,
            "need a successful candidate check for this benchmark")
    key = row["target"]
    item = json.loads((work / "submission.json").read_bytes())
    require(digest(encode(item)) == row["submission_sha256"], "submission changed")
    if row["operation"] == "check-batch":
        proposals = item
        require(sorted(proposals) == row["targets"], "batch targets changed")
        if partial:
            manifest = json.loads((work / "manifest.json").read_bytes())
            require(digest(encode(manifest["files"])) == row["source_sha256"]
                    and all(manifest["inputs"].get(k) == v for k,v in proposals.items()),
                    "changed batch manifest")
            good = verified_subset(work, row, manifest["inputs"])
            require(good == row["verified"] and not args.replace, "changed subset or partial replacement")
            proposals = {k: item[k] for k in good}
    else:
        proposals = {key: item}
    with inv.lock():
        entries = inv.selected()
        require(schedule.remaining()>0, 'Acceptance deadline passed')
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
        require(digest(encode(hashes)) == row["subset_sha256" if partial else "source_sha256"],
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
            # Direct declared edges of this accepted version, not proof-term use.
            prior_libraries = {lib for v in before.values() for lib in libraries(v)}
            tx["previously_published"] = sorted(prior_libraries.intersection(
                lib for v in proposals.values() for lib in libraries(v)))
            tx["direct_dependencies"] = {
                k: {**{dep: digest(encode(entries[dep])) for dep in v["imports"]},
                    **{lib: lib[8:] for lib in libraries(v)}}
                for k, v in proposals.items()}
            tx["helpers"] = {k:[dict(name=name, helper_id=k+"/"+name,
                                    aux_version=digest(v["aux"].encode())) for name in
                                    re.findall(r"(?m)^\s*(?:lemma|theorem|corollary|lemmas)\s+([\w']+)",v["aux"])]
                             for k,v in proposals.items() if v["aux"]}
            require(schedule.remaining()>0, 'Acceptance deadline passed')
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
        if row["status"] not in ("passed", "partial") or row["operation"]=="checkpoint":
            continue
        partial = row["status"] == "partial"
        targets = row["subset_ids"] if partial else row["filled"]
        if all(k in entries for k in targets):
            files, _ = inv.sources(entries, row["verified"] if partial else row["ids"])
            if digest(encode(file_hashes(files))) == row["subset_sha256" if partial else "source_sha256"]:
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
    lib = sub.add_parser("library", help="Package a helper draft. Only checked consumers can publish it.")
    lib.add_argument("file", type=Path)
    lib.add_argument("--dep", action="append",default=[])
    lib.add_argument("--arch",action="store_true")
    sub.add_parser("list", help="list contract IDs and names")
    sub.add_parser("inspect", help="show result and verify snapshot hashes").add_argument("run")
    show = sub.add_parser("show", help="show the fixed contract and selected proof")
    show.add_argument("id")
    show.add_argument("--target", help="Consumer of this provider")
    view = show.add_mutually_exclusive_group()
    view.add_argument("--statement", action="store_true", help="Fixed context and statement only")
    view.add_argument("--declaration", help="One selected auxiliary declaration by name")
    view.add_argument("--aux-lines", help="Inclusive 1-based FIRST:LAST in the selected aux")
    sub.add_parser("status", help="checked selections and recent runs").add_argument("--limit", type=int, default=10)
    a = sub.add_parser("accept", help="select a successful check by run ID")
    a.add_argument("run")
    a.add_argument("--replace", action="store_true")
    a.add_argument("--partial", action="store_true", help="allow only the checked subset of a partial batch")
    c = sub.add_parser("check", help="check a proof body or recheck a selection")
    c.add_argument("id")
    c.add_argument("file", nargs="?", help="UTF-8 proof body or - for stdin")
    c.add_argument("--library", type=Path, action="append",default=[])
    c.add_argument("--aux", help="local helper declarations file")
    c.add_argument("--dep", action="append", default=[], help="selected ID to import (repeatable)")
    batch = sub.add_parser("check-batch", help="check an ID to submission JSON map together")
    batch.add_argument("--partial", action="store_true", help="verify independent successes on failure (exit 3)")
    batch.add_argument("file", help="JSON file or - for stdin")
    b = sub.add_parser("build", help="generate and verify repository with Isabelle")
    b.add_argument('--save-recovery', action='store_true',help='Save a verified recovery heap during cold build')
    b.add_argument("--periodic",action="store_true",help="skip recently built partial snapshots")
    g = sub.add_parser("generate", help="emit a repository without checking")
    for cmd in (b, g):
        cmd.add_argument("--full", action="store_true", help="include unfilled contracts with oops")
    for cmd in (c, b, batch):
        cmd.add_argument("--timeout", type=int, default=0, help="native wall seconds, 0 unlimited")
    for cmd in (c, batch):
        route = cmd.add_mutually_exclusive_group()
        route.add_argument('--auto', action='store_true')
        route.add_argument('--resident', action='store_true', help='reuse unchanged imports in a running refine serve process')
    server = sub.add_parser('serve')
    server.add_argument('--lane',type=int,default=1)
    server.add_argument('--checkpoint')
    snap = sub.add_parser('checkpoint')
    snap.add_argument('--expected-reuse', type=int, required=True)
    snap.add_argument('providers',nargs='+')
    snap.add_argument('--timeout',type=int,default=4500)
    args = p.parse_args()
    if os.getenv("PM_CHECKER_POLICY") == "fixed-cold":
        args.auto = False
        require(args.op != "serve" and not getattr(args, "resident", False), "Cold checks only")
    inv = Inventory(args.synthetic)
    if health.paused() and args.op in ('check','check-batch','build','serve','checkpoint'):
        raise ValueError('Model paused')
    if args.op == "build":
        require(not (args.full and args.save_recovery),'Recovery requires a filled selection')
        with schedule.build(inv, args.periodic and not args.full, args.full) as run:
            return inv.execute(args) if run else 0
    if args.op == 'checkpoint':
        args.heap_limits = heaps.policy(args.expected_reuse)
        require(args.timeout > 0, "Checkpoint timeout must be positive")
        return inv.execute(args)
    if args.op == 'serve':
        for attempt in range(3):
            code = serve(inv, args.lane, args.checkpoint)
            if code not in (137, -9) or attempt == 2:
                return code
            tr.emit("service_restart", service="resident", returncode=code, retry=attempt+1)
            time.sleep(2**attempt)
    if args.op == "library":
        lib = dict(aux=args.file.read_text(), imports=list(dict.fromkeys(args.dep)), arch=args.arch)
        library_name(lib)
        require(set(lib["imports"]) <= inv.selected().keys(), "Library requires selected imports")
        print(json.dumps(lib))
    elif args.op == "list":
        for key, contract in inv.by_id.items():
            print(key, contract["name"])
    elif args.op == "show":
        if args.target:
            inv.contract(args.target)
        if __package__:
            from .knowledge_events import aux_excerpt, body_access
        else:
            from knowledge_events import aux_excerpt, body_access
        contract = inv.contract(args.id)
        selected = None if args.statement else inv.selected().get(args.id)
        if args.declaration is not None or args.aux_lines is not None:
            require(selected, "No selected proof available")
            rendered, access = aux_excerpt(selected["aux"], args.declaration, args.aux_lines)
            view = "declaration" if args.declaration is not None else "aux_lines"
        else:
            view = "statement" if args.statement else "full"
            rendered = (("\n".join([*contract["context"], contract["statement"]])+"\n").encode()
                        if args.statement else inv.render(args.id, selected))
            access = body_access("show", selected["aux"] if selected else "", contract["name"])
        tr.emit("provider_read" if selected else "contract_read",
                target_ids=[args.target] if args.target else [], provider=args.id, view=view,
                version=digest(encode(selected)) if selected else None, output_bytes=len(rendered),
                access=access)
        print(rendered.decode(), end="")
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
