"""Run in a disposable workspace with a Probe server for the --native cases."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class LiveFacts(unittest.TestCase):
    def setUp(self):
        from .work import live_facts
        self.live = live_facts
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = "2" * 32
        self.request = self.root / "state/probe-3" / self.run / "input"
        self.request.parent.mkdir(parents=True)
        self.context = self.root / "context"
        self.context.write_text('lemma demo: assumes H: "x" shows "x"\nproof -')
        self.records = ("PROBE_RESULT\t{run}\tassumption\tH\tx\n"
                        "PROBE_RESULT\t{run}\tgoal\t-\tx\n"
                        "PROBE_RESULT\t{run}\tbinding\tx\tbool\n"
                        "PROBE_ANSWER {run} 1\n")
        self.prefix = b"dep\x01"
        self.status = "partial"
        for change in (patch.object(live_facts, "ROOT", self.root),
                       patch.object(subprocess, "run", self.probe)):
            change.start()
            self.addCleanup(change.stop)

    def probe(self, argv, *, input, **kwargs):
        self.argv = argv
        self.request.write_bytes(self.run.encode() + b"S1" + self.prefix + input.encode())
        out = (f"{self.run} {self.status} 0.12\n" + self.records.format(run=self.run)
               + f"proof (state)\nPROBE_DONE {self.run}\n")
        return subprocess.CompletedProcess(argv, int(self.status != "finished"), out, "")

    def test_negative_fact_needs_unmodified_arch_request_and_complete_error(self):
        self.status = 'error'
        self.records = 'PROBE_ERROR Undefined fact: "x"\n'
        def confirmed():
            return self.live.lookup("fact","x").get("confirmed_undefined",False)
        self.assertFalse(confirmed())  # nonempty prefix
        self.prefix = b''
        self.assertTrue(confirmed())
        self.status = 'timeout'
        self.assertFalse(confirmed())
        self.status = 'error'
        self.records = 'PROBE_ERROR Undefined fact: "different"\n'
        self.assertFalse(confirmed())

    def test_partial_proof_observation_keeps_imports_and_state_local(self):
        result = self.live.lookup("local", context=self.context, target="c0001",
                                  deps=["c0023"], library_paths=["library"], prefix_paths=["aux"])
        self.assertEqual(self.argv[2:], ["probe", "--raw", "--purpose=query", "--target=c0001",
                                        "--dep=c0023", "--prefix=aux", "--library=library"])
        self.assertEqual(result["goals"], ["x"])
        self.assertEqual(result["bindings"], [dict(name="x", type="bool")])
        self.assertEqual(result["probe_status"], "partial")
        self.assertEqual(result["status"], "finished")
        self.assertFalse(result["publishable"])
        hit, = result["hits"]
        self.assertEqual(hit["name"], "H")
        self.assertEqual(hit["kind"], "assumption")
        self.assertEqual(hit["origin"], "local")
        self.assertEqual(hit["probe_id"], self.run)
        self.assertEqual(hit["state"], "observed")
        self.assertFalse(hit["publishable"])
        self.prefix = b"modified dependency\x01"
        changed = self.live.lookup("local", context=self.context)
        self.assertNotEqual(result["scope_hash"], changed["scope_hash"])
        self.assertNotEqual(hit["id"], changed["hits"][0]["id"])
        self.context.write_text("lemma demo: \"True\"")
        self.assertNotEqual(changed["scope_hash"],
                            self.live.lookup("local", context=self.context)["scope_hash"])

    def test_unbound_evidence_and_incomplete_probes_yield_no_hits(self):
        records = self.records
        for self.records in (records.replace("{run}", "old"), records.replace("ANSWER", "IGNORED"),
                             records.replace(" 1\n", " 0\n"), records + "PROBE_ERROR Timeout\n"):
            result = self.live.lookup("local", context=self.context)
            self.assertEqual(result["hits"], [])
            self.assertEqual(result["status"], "error")
        self.records = records
        self.status = "timeout"
        self.assertEqual(self.live.lookup("local", context=self.context)["status"], "timeout")
        self.status = "finished"
        self.prefix = b"mismatch"
        self.assertFalse(self.live.lookup("local", context=self.context)["hits"])

    def test_bad_requests_never_launch_a_probe(self):
        for args, kw in [(("fact", "x\nthm y"), {}), (("fact", "TrueI ML"), {}),
                         (("pattern", "x\x01y"), {}), (("term", '""'), {}),
                         (("local",), {}), (("term", "True"), {"limit": 51}),
                         (("term", "True"), {"prefix_paths": ["-"]})]:
            with self.assertRaises(ValueError):
                self.live.lookup(*args, **kw)
        self.assertFalse(self.request.exists())

    def test_empty_and_missing_service(self):
        self.records = "PROBE_ANSWER {run} 0\n"
        self.status = "finished"
        result = self.live.lookup("pattern", "x")
        self.assertEqual(result["status"], "finished")
        self.assertFalse(result["hits"])
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, "", "No Probe service. Start ./pm probe-server")):
            self.assertEqual(self.live.lookup("term", "x")["status"], "service_lost")


def native_cases():
    sys.path.insert(0, str(Path.cwd()))
    from live_facts import lookup
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "local"
        script.write_text('lemma test: fixes a :: nat assumes H: "a = 2" shows "a = 2"\n'
                          'proof -\n have lower: "a > 1" using H by simp\n')
        result = lookup("local", context=script)
        assert result["status"] == "finished" and result["probe_status"] == "partial", result
        assert result["goals"] == ["a = 2"] and result["bindings"] == [{"name":"a","type":"nat"}]
        assert {"H", "lower"} <= {h["name"] for h in result["hits"]}, result
        assert all(h["origin"] == "local" and not h["publishable"] for h in result["hits"])
        assert lookup("local", "lower", context=script, limit=1)["hits"][0]["name"] == "lower"
        assert lookup("fact", "H", context=script)["hits"][0]["preview"] == "a = 2"
        assert lookup("fact", "H")["status"] == "error"
        assert "nat" in lookup("term", "a + 5", context=script)["hits"][0]["preview"]
        assert "[]" in lookup("fact", 'guard_mask_shift[where guard="[]"]')["hits"][0]["preview"]
        match = lookup("pattern", "no_fail _ (machine_op_lift _)")
        assert any(h["name"].endswith("no_fail_machine_op_lift") for h in match["hits"]), match
        print("Local assumptions, goals, bindings, scope isolation, terms, attributes and patterns passed")


if __name__ == "__main__" and sys.argv[1:] == ["--native"]:
    native_cases()
