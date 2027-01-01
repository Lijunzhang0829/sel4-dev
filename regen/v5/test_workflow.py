import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from regen.v5.__main__ import prepare

HERE = Path(__file__).parent


def candidate(*deps, proof="by simp"):
    return dict(proof=proof, aux="", imports=list(deps))


class Workflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.source = self.base / "source.json"
        data = dict(contracts=[dict(id=f"c{i:04}", name=f"demo_{i}", context=[],
                                    statement=f'lemma demo_{i}: "True"', secret="not included")
                               for i in range(1, 6)])
        self.source.write_text(json.dumps(data))
        self.stage = self.base / "stage"
        prepare(self.source, self.stage)
        self.work = self.stage / "work"
        self.home = self.work / "state/synthetic"
        (self.work / "synthetic").mkdir()
        (self.work / "synthetic/contracts.json").write_bytes((self.stage / "task/benchmark.json").read_bytes())
        # Fake only the external native process. All CLI and file transactions are real.
        tool = self.base / "isabelle"
        tool.write_text('#!/bin/sh\necho HARNESS_COMPLETE\n')
        tool.chmod(0o755)

    def pm(self, *args, fail=False):
        r = subprocess.run([str(self.work/"pm"), "--synthetic", *args], cwd=self.work, text=True,
                           capture_output=True, env=dict(os.environ, PATH=str(self.base)+":"+os.environ["PATH"]))
        self.assertEqual(r.returncode != 0, fail, r.stdout+r.stderr)
        return r.stdout.strip()

    def test_controlled_route_normalizes_new_submissions_only(self):
        self.pm('plan','main')
        f = self.work/'queued.json'
        def submit(i,*flags):
            f.write_text(json.dumps({'c%04d'%i:candidate()}))
            return self.home/'jobs'/(self.pm('submit',f,*flags)+'.json')
        with patch.dict(os.environ,PM_CONTROLLED_ROUTE='',PM_CHECKER_POLICY='choice'):
            before = submit(1)
            with patch.dict(os.environ,PM_CONTROLLED_ROUTE='auto-v4'):
                for i,flags in enumerate([[],['--resident'],['--auto']],2):
                    job = json.loads(submit(i,*flags).read_bytes())
                    self.assertTrue(job['auto'])
                    self.assertFalse(job['resident'])
            self.assertFalse(json.loads(before.read_bytes())['auto'])

    def test_open_group_reuse_and_regroup_rollback(self):
        groups = [dict(name=name, contract_ids=ids) for name,ids in (
            ('A',['c0001','c0005']),('B',['c0002']),('C',['c0003']),('D',['c0004']))]
        (self.work/'synthetic/theory-plan.json').write_text(json.dumps(dict(theories=groups)))
        self.pm('plan','main')
        provider = candidate()
        provider['aux'] = 'lemma shared_hint: "True" by simp'
        self.commit({'c0001':provider})
        hit = json.loads(self.pm('find','shared_hint'))[0]
        self.assertEqual((hit['state'],hit['id']),('selected','c0001'))
        self.commit({'c0002':candidate('c0001')})
        self.assertNotIn('c0005',json.loads((self.home/'selected.json').read_bytes()))
        self.pm('need','main','c0003','c0002','use verified')
        self.pm('need','main','c0004','c0003','next')
        board = self.home/'board.json'
        prior = board.read_bytes()
        self.pm('regroup','main','c0004','A','--from','D','--reason','unsafe',fail=True)
        self.assertEqual(board.read_bytes(),prior)
        self.pm('need','main','c0005','c0004','new dependency')
        revised = json.loads(board.read_bytes())
        self.assertNotEqual(revised['theory_of']['c0005'],revised['theory_of']['c0001'])
        self.assertIn('theory_conflicts',revised['events'][-1])
        self.assertIn('c0004',revised['needs']['c0005'])
        self.assertEqual(json.loads(self.pm('find','shared_hint'))[0]['state'],'selected')

    def batch(self, data):
        f = self.work / "input.json"
        f.write_text(json.dumps(data))
        return self.pm("check-batch", f).split()[0]

    def commit(self, data):
        self.pm("accept", self.batch(data))

    def test_load_telemetry_preserves_explicit_target_requirement(self):
        self.commit({"c0001": candidate()})
        (self.base/"isabelle").write_text(
            '#!/bin/sh\n'
            'echo \'Loading theory "Refine_Proofs.Goal_c0001" (required by "Refine_Proofs.Goal_c0002")\'\n'
            'echo \'Loading theory "Refine_Proofs.Goal_c0002" (required by "Refine_Proofs.Goal_c0003")\'\n'
            'echo \'Loading theory "Refine_Proofs.Goal_c0003"\'\n'
            'echo HARNESS_COMPLETE\n')
        run = self.batch({"c0002": candidate("c0001"), "c0003": candidate("c0002")})
        result = json.loads((self.home/"runs"/run/"result.json").read_bytes())
        self.assertEqual(result["loaded"], ["c0001","c0003"])

    def test_restore_independent_batch_target_and_ignore_synthetic(self):
        from regen.v5.restore import verify
        native = self.work/"native.py"
        native.write_text(native.read_text().replace("/task/benchmark.json", str(self.stage/"task/benchmark.json")))
        state = self.work/"state"
        log = self.base/"log"
        (log/"cutoff").mkdir(parents=True)
        (log/"result.json").write_text('{"native_slots":4}')

        def cli(*args):
            return subprocess.check_output([str(self.work/"pm"), *args], cwd=self.work,
                text=True, env=dict(os.environ, PATH=str(self.base)+":"+os.environ["PATH"],
                                    CAMPAIGN_ID="fixture", PM_AGENT="main")).split()[0]

        def cutoff():
            shutil.copy(state/"refine/selected.json", log/"cutoff")
            shutil.copy(state/"timeline.jsonl", log)
            self.assertEqual(verify(self.stage, self.base, "fixture"), 2)

        cli("plan", "a", "b")
        path = self.work/"batch.json"
        path.write_text(json.dumps(dict(c0001=candidate(), c0002=candidate())))
        original = cli("check-batch", path)
        cli("accept", original)
        cutoff()
        path.write_text(json.dumps(dict(c0001=candidate(proof="by auto"))))
        cli("accept", cli("check-batch", path), "--replace")
        cutoff()
        cli("--synthetic", "check-batch", path)
        cutoff()
        (state/"refine/runs"/original/"repo/Goal_c0002.thy").write_text("changed")
        with self.assertRaisesRegex(ValueError, "Changed theory"):
            verify(self.stage, self.base, "fixture")

    def test_restore_requires_transitive_inputs(self):
        from regen.v5.restore import confirmed_targets
        inputs = dict(a=candidate(), b=candidate("a"), c=candidate("b"), d=candidate())
        changed = dict(inputs, a=candidate(proof="by auto"))
        self.assertEqual(confirmed_targets(inputs, changed, ["c", "d"]), {"d"})
        self.assertEqual(confirmed_targets(inputs, inputs, ["c", "d"]), {"c", "d"})
        self.assertFalse(confirmed_targets(dict(c=inputs["c"]), inputs, ["c"]))

    def test_checkpoint_queue_timeout(self):
        import fcntl
        self.commit(dict(c0001=candidate()))
        with (self.home/"heap-build.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            run = self.pm("checkpoint", "--timeout", "1", "--expected-reuse", "3",
                          "c0001", fail=True).split()[0]
        row = json.loads((self.home/"runs"/run/"result.json").read_bytes())
        self.assertEqual(row["status"], "timeout")
        self.assertGreaterEqual(row["queue_s"], 0.95)
        self.assertEqual(row["execution_s"], 0)
        self.assertEqual(row["total_s"], row["queue_s"])

    def test_handoff(self):
        self.pm("plan", "main")
        self.pm("join", "lookup")
        self.pm("assign", "lookup", "c0002", "c0003", "--from", "main")
        self.pm("need", "lookup", "c0002", "c0001", "helper")
        self.pm("note", "main", "PRIVATE_HISTORY")
        self.pm("handoff", "missing", fail=True)
        self.pm("handoff", "lookup", "--target", "c0001", fail=True)
        view = json.loads(self.pm("handoff", "lookup"))
        self.assertEqual(view["providers"], [])
        self.assertEqual(view["focus"][0]["waiting"], ["c0001"])
        lib = dict(aux='lemma demo: "True" by simp', imports=[], arch=False)
        self.commit({"c0001":dict(candidate(),libraries=[lib])})
        f = self.work / "queued.json"
        f.write_text(json.dumps({"c0003":candidate()}))
        job = self.pm("submit", f)
        raw = self.pm("handoff", "lookup")
        self.assertNotIn("PRIVATE_HISTORY", raw)
        self.assertNotIn("by simp", raw)
        view = json.loads(raw)
        self.assertEqual(view["pending"], {"c0003":job})
        self.assertEqual([x["id"] for x in view["focus"]], ["c0002"])
        self.assertEqual(view["providers"][0]["id"], "c0001")
        self.assertEqual(view["library_hints"][0]["lemma"], "demo")
        self.pm("assign", "main", "c0002", "--from", "lookup")
        self.pm("handoff", "lookup", "--target", "c0002", fail=True)

    def test_plan_share_transfer(self):
        self.pm("plan", "a", "b", "c")
        tasks = json.loads(self.pm("tasks"))
        self.assertEqual(len(tasks), 5)
        p, q = tasks[-1], tasks[0]
        self.pm("need", q["owner"], q["id"], p["id"], "object access")
        self.assertEqual(json.loads(self.pm("tasks"))[0]["id"], p["id"])
        src = self.work / "helper"
        src.write_text('lemma shared_access: "True" by simp')
        self.pm("share", p["owner"], p["id"], src)
        hit = json.loads(self.pm("find", "shared_access"))[0]
        self.assertEqual(hit["state"], "draft")
        self.assertEqual(self.pm("draft", p["id"], hit["version"]), src.read_text())
        self.assertFalse((self.home / "selected.json").exists())
        src.write_text('lemma changed: "True" by simp')
        self.pm("share", p["owner"], p["id"], src)
        self.pm("draft", p["id"], hit["version"], fail=True)
        other = "b" if p["owner"] != "b" else "a"
        self.pm("assign", other, p["id"], "--from", p["owner"])
        self.pm("assign", other, p["id"], "--from", p["owner"], fail=True)
        self.assertEqual(len(json.loads(self.pm("events", "--since", "3"))), 2)
        self.commit({p["id"]: candidate()})
        self.assertEqual(json.loads(self.pm("tasks"))[0]["ready"], [p["id"]])

    def test_invalidation_and_stale_receipt(self):
        self.commit(dict(c0001=candidate(), c0002=candidate("c0001"), c0003=candidate("c0001"),
                         c0004=candidate("c0002", "c0003")))
        stale = self.batch(dict(c0005=candidate("c0004")))
        self.pm("build")
        run = self.batch(dict(c0001=candidate(proof="by auto")))
        self.pm("accept", run, fail=True)
        self.pm("accept", run, "--replace")
        self.pm("accept", stale, fail=True)
        self.assertEqual(set(json.loads((self.home/"selected.json").read_bytes())), {"c0001"})
        self.assertFalse((self.home / "built").is_symlink())
        self.assertEqual(len(json.loads((self.home/"invalidated"/(run+".json")).read_bytes())), 3)

    def test_concurrent_jobs_and_recovery(self):
        jobs = []
        for i in range(1, 4):
            f = self.work / f"{i}.json"
            f.write_text(json.dumps({f"c{i:04}":candidate()}))
            jobs.append(self.pm("submit", f))
        file = self.home / "jobs" / (jobs[0]+".json")
        file.write_text(json.dumps(dict(json.loads(file.read_bytes()), state="running", attempts=1)))
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            calls = [pool.submit(self.pm, "worker", "--once", "--floor-gib", "0") for _ in jobs]
            self.assertEqual(set(f.result() for f in calls), set(jobs))
        results = json.loads(self.pm("poll", *jobs, "--wait", "1"))
        self.assertEqual(results[0]["attempts"], 2)
        self.assertTrue(all(j["state"]=="accepted" for j in results))
        self.assertEqual(len(json.loads((self.home / "selected.json").read_bytes())), 3)

        events = [json.loads(x) for x in (self.home.parent/"timeline.jsonl").read_text().splitlines()]
        self.assertEqual(sum(e["event_type"]=="job_abandoned" for e in events), 1)
        completed = {e["job_id"]:e["execution_id"] for e in events if e["event_type"]=="job_finished"}
        self.assertEqual(completed, {j["id"]:j["execution_id"] for j in results})
        self.assertEqual(set(completed.values()), {e["execution_id"] for e in events
                                                  if e["event_type"]=="native_started"})

    def test_interrupted_selection(self):
        self.commit(dict(c0001=candidate()))
        path = self.home.parent/"timeline.jsonl"
        tx = next(json.loads(line) for line in path.read_text().splitlines()
                  if json.loads(line)["event_type"]=="selection_prepared")
        pending = self.home/"selection.pending"
        for expected in ("selection_committed","selection_aborted"):
            pending.write_text(json.dumps(tx))
            self.pm("status")
            self.assertFalse(pending.exists())
            self.assertEqual(json.loads(path.read_text().splitlines()[-1])["event_type"],expected)
            tx["before"],tx["after"] = tx["after"],tx["before"]

    def test_probe_killed_in_queue(self):
        import fcntl
        import time
        from regen.v5.tooling.vero.isabelle import campaign_log as audit
        # Redirect only the staged benchmark path. Exercise real CLI, lock and process exit.
        native = self.work/"native.py"
        native.write_text(native.read_text().replace("/task/benchmark.json", str(self.stage/"task/benchmark.json")))
        state = self.home.parent
        path = state/"timeline.jsonl"
        with (state/"probe/lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with subprocess.Popen([str(self.work/"pm"),"probe","--raw"], cwd=self.work,
                                  stdin=subprocess.DEVNULL, env=dict(os.environ,CAMPAIGN_ID="fixture",
                                      PM_AGENT="main", PM_ATTEMPT="draft")) as proc:
                try:
                    until = time.monotonic()+5
                    while not any(e.get("event_type")=="probe_queued" for e in audit.lines(path)):
                        self.assertIsNone(proc.poll())
                        self.assertLess(time.monotonic(),until)
                        time.sleep(.02)
                finally:
                    proc.terminate()
                    proc.wait(timeout=3)
        events = list(audit.lines(path))
        self.assertEqual(events[0]["attempt_id"],"draft")
        result = audit.audit_timeline(events,{},"fixture")
        self.assertEqual(result["unfinished"],{"probe_finished":1})
        self.assertNotIn("probe_acquired",result["counts"])
        self.assertFalse(result["unidentified"])

    def test_environment_pair(self):
        from regen.v5.tooling.vero.isabelle import campaign_log as audit
        files = dict.fromkeys(["/parent-heaps/x/Semantic_Base", "/task/benchmark.json",
                               "/work/pm","/runtime/codex","/task/PROMPT.md"],"abc")
        baseline = dict(config=dict(threads=2), files=files, source_revision="r", image_digest="i")
        other = {**baseline, "files":{**files,"/task/PROMPT.md":"other"}}
        self.assertFalse(audit.pair_differences(baseline,other))
        other["config"] = dict(threads=1)
        other["files"]["/work/pm"] = "modified"
        self.assertEqual(audit.pair_differences(baseline,other),["config","files"])
        self.assertIn("missing_image_digest",audit.pair_differences(baseline,dict(other,image_digest=None)))

    def test_timeline_damage(self):
        from regen.v5.tooling.vero.isabelle import campaign_log as audit
        event = dict(campaign_id="a", event_id="1", event_type="gate_queued", gate_id="x")
        path = self.base/"torn"
        path.write_text(json.dumps(event)+"\n{")
        events = list(audit.lines(path))
        events.extend([dict(event,event_type="gate_acquired",slot=1)]*2)
        result = audit.audit_timeline(events, {}, "a")
        self.assertEqual(result["unfinished"]["gate_released"], 1)
        self.assertEqual(result["issues"], dict(torn=1,duplicate_event=2,slot_conflict=1,initial_plan=1))

    def test_cross_owner_report_and_visibility(self):
        self.pm("plan", "a", "b", "c")
        tasks = json.loads(self.pm("tasks"))
        provider = tasks[0]
        consumer = next(x for x in tasks if x["owner"] != provider["owner"])
        item = candidate()
        item["aux"] = 'lemma shared_helper: "True" by simp'
        self.commit({provider["id"]: item, consumer["id"]: candidate(provider["id"])})
        hit = json.loads(self.pm("find", "shared_helper"))[0]
        self.assertEqual((hit["state"], hit["id"]), ("selected", provider["id"]))
        report = json.loads(self.pm("report"))
        self.assertEqual(report["cross_owner_imports"], 1)
        self.assertEqual(report["named_lemma_declarations"], 1)
        self.assertEqual(report["timings"]["check-batch"]["results"], {"passed": 1})

    def test_rejections(self):
        f = self.work / "batch"
        for data in [dict(c0001=candidate("c0001")), dict(c0001=candidate("c0002")),
                     dict(c0001=candidate(proof="sorry")), dict(c0006=candidate())]:
            f.write_text(json.dumps(data))
            self.pm("check-batch", f, fail=True)
        run = self.batch(dict(c0001=candidate()))
        (self.home/"runs"/run/"repo/Goal_c0001.thy").write_text("changed")
        self.pm("accept",run,fail=True)
        self.assertFalse((self.home/"selected.json").exists())

    def test_missing_dependency_rejected_before_queue(self):
        batch = self.work / "bad.json"
        batch.write_text(json.dumps(dict(c0001=candidate("c0002"))))
        self.pm("submit", batch, fail=True)
        self.assertEqual(list((self.home/"jobs").glob("*.json")), [])

    def test_partial_snapshot_survives_growth(self):
        self.commit(dict(c0001=candidate()))
        self.pm("build")
        self.commit(dict(c0002=candidate("c0001")))
        with patch.dict(os.environ, CAMPAIGN_ID="test", CAMPAIGN_SECONDS="300"), patch.object(
                sys, "path", [str(self.stage/"tooling"), *sys.path]):
            from regen.v5.task import agent_harness_campaign as app
        with patch.multiple(app, STATE=self.home, TASK=self.stage/"task", LOG=self.stage/"log"):
            expected = {"c0001", "c0002"}
            self.assertFalse(app.verified_snapshot(expected, exact=True))
            self.assertTrue(app.freeze_snapshot(expected))
            cutoff = self.stage/"log/cutoff"
            self.assertEqual(set(json.loads((cutoff/"built-selection.json").read_bytes())), {"c0001"})
            self.assertEqual(set(json.loads((cutoff/"selected.json").read_bytes())), expected)

    def test_snapshot(self):
        self.commit(dict(c0001=candidate()))
        self.pm("build")
        with patch.dict(os.environ, CAMPAIGN_ID="test", CAMPAIGN_SECONDS="300"), \
             patch.object(sys, "path", [str(self.stage/"tooling"), *sys.path]):
            from regen.v5.task import agent_harness_campaign as app
        with patch.multiple(app, STATE=self.home, TASK=self.stage/"task", LOG=self.stage/"log"):
            self.assertTrue(app.verified_snapshot({"c0001"}))
            (self.home/"built/Goal_c0001.thy").write_text("bad bytes")
            self.assertFalse(app.verified_snapshot({"c0001"}))
            (self.home/"built/Goal_c0001.thy").unlink()
            self.assertFalse(app.freeze_snapshot({"c0001"}))

    def test_resume_rebinds_existing_threads_before_cli_start(self):
        from regen.v5.tooling.vero.isabelle.response_usage import ResponseUsageCollector
        from regen.v5.tooling.vero.isabelle.telemetry import EventLog
        log = EventLog(self.base/"metrics", {"schema_version":1, "run_id":"resume"})
        sessions = self.base/"sessions"
        sessions.mkdir()
        for i in (1, 2):
            log.emit("invocation_started", event_id=f"start:{i}", timestamp=i*10, invocation_id=str(i))
            for thread in ("root", "child"):
                path = sessions/(thread+".jsonl")
                with path.open("a") as f:
                    if i == 1:
                        source = {} if thread=="root" else {"parent_thread_id":"root"}
                        print(json.dumps(dict(type="session_meta", payload=dict(id=thread, source=source))),file=f)
                    payload = dict(thread_id=thread, response_id=f"{thread}-{i}", usage=dict(
                        input_tokens=2, output_tokens=1, total_tokens=3))
                    print(json.dumps(dict(type="token_usage_record", timestamp=i*10+1, payload=payload)),file=f)
            cli = self.base/"cli"
            cli.write_text('{"type":"thread.started","thread_id":"root"}\n' if i==1 else "")
            collector = ResponseUsageCollector(log, codex_home=self.base, cli_events=cli,
                invocation_id=str(i), model="test", reasoning_effort="medium", exclusive_home=True)
            collector.poll()
            collector.poll()
            self.assertEqual(collector.summary()["usage"]["total_tokens"], 6)
            self.assertEqual({r["role"] for r in collector.records.values()}, {"repository_agent", "subagent"})

        from regen.v5.tooling.vero.isabelle import campaign_log as audit
        for _ in range(2):
            report, checks = audit.finalize(log,self.base,self.base,self.home,15)
            self.assertEqual(report["known_usage"]["total_tokens"],12)
            self.assertEqual(report["after_deadline"]["total_tokens"],6)
            self.assertFalse(any(checks["session_diff"].values()))
            self.assertTrue(checks["projection_ok"])
        with (log.directory/"events.jsonl").open("a") as f:
            f.write("{")
        self.assertFalse(audit.finalize(log,self.base,self.base,self.home,15)[1]["projection_ok"])

    def test_probe_aux_boundary(self):
        import runpy
        from regen.v5.work import native
        arch = "context begin interpretation Arch ."
        aux = self.base / "local"
        aux.write_text('lemma local_fact: "True" by simp')
        proof = self.base / "body"
        proof.write_text("by simp")
        with patch.dict(sys.modules, native=native):
            main = runpy.run_path(str(self.work/"probe"))["main"]
        for depth, raw, split in [(0, False, True), (1, False, True),
                                  (2, False, False), (1, True, False)]:
            argv = ["probe", "c0001", str(proof), "--aux", str(aux)]
            if raw:
                argv.append("--raw")
            with patch.object(native.tr, "ROOT", self.work), patch.object(sys, "argv", argv), patch.dict(main.__globals__, ROOT=self.work), \
                 patch.dict(main.__globals__, Inventory=lambda: self), \
                 patch.object(self, "contract", create=True, return_value=dict(
                     context=[arch]*depth, statement='lemma target: "True"')), \
                 patch("uuid.uuid4") as token:
                token.return_value.hex = "run%d%d" % (depth, raw)
                # The test has no server. Inspect the serialized request before dispatch.
                with self.assertRaises(FileNotFoundError):
                    main()
                body = (self.work/"state/probe"/token.return_value.hex/"input").read_text()
                self.assertEqual(chr(1) in body, split)
                if depth == 2:
                    self.assertIn(arch+"\n"+aux.read_text(), body)

    def test_inventory_isolation(self):
        self.assertNotIn("secret", (self.stage/"task/benchmark.json").read_text())
        with self.assertRaises(FileExistsError):
            prepare(self.source, self.stage)
        self.pm("list")
        spec = self.work/"synthetic/contracts.json"
        spec.write_text(spec.read_text().replace("demo_1", "other"))
        self.pm("status", fail=True)
