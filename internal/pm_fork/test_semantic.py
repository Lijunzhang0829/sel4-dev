"""Offline contract tests for semantic inventories and v5 warm-up receipts."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from regen.v5.work.pmtrace import fingerprint

from .semantic import capture, validate_rebuilt, verify


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


class SemanticTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "work/state"
        self.home = self.state / "refine"
        lib = dict(arch=False, imports=[], aux="lemma example: True by simp")
        self.selected = {"c0002": dict(imports=["c0001"], proof="b"),
                         "c0001": dict(imports=[], proof="a", libraries=[lib])}
        write(self.home/"selected.json", self.selected)
        self.parts = ["first\n", "second\n"]
        self.keys = [fingerprint(["1", self.parts]), fingerprint(["1", self.parts[:1]])]
        for name in ("probe", "probe-2", "probe-long"):
            lane = self.state / name
            write(lane/"prefixes.json", dict(generation=name, keys=self.keys))
            run = "a"*32
            (lane/run).mkdir()
            (lane/run/"input").write_text(run+"s1"+chr(1).join(self.parts+["candidate"]))
            (lane/"probes.jsonl").write_text(json.dumps(dict(run=run, prefix_bytes=13))+"\n{")
        pinned = {"c0001": fingerprint([self.selected["c0001"], []])}
        self.heap = "e"*32
        for lane in (1, 3):
            name = "service.json" if lane == 1 else "service-3.json"
            generation = str(lane)*32
            write(self.home/name, dict(lane=lane, path=f"/work/state/refine/services/{generation}",
                                       pinned=pinned, checkpoint=self.heap))
            write(self.home/"services"/generation/"cost.json", dict(versions=pinned))
        job = self.home / "runs" / self.heap
        write(job/"result.json", dict(run=self.heap, ids=["c0001"], operation="checkpoint",
                                      status="passed", returncode=0, heap_sha256="f"*64))
        write(job/"manifest.json", dict(inputs={"c0001": self.selected["c0001"]}))
        image = job / "heap/test/PM_Warm"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"fixture")

    def test_pinned_multiple_lanes_and_version_closure(self):
        snapshot = capture(self.root)
        self.assertEqual(snapshot["warnings"], [])
        self.assertEqual(len(snapshot["libraries"]), 1)
        self.assertTrue(snapshot["heaps"][self.heap]["compatible"])
        self.assertEqual(snapshot["residents"]["service-3.json"]["pinned"]["c0001"],
                         snapshot["versions"]["c0001"])
        self.assertEqual(set(snapshot["probes"]), {"probe", "probe-long", "probe-2"})
        self.assertEqual(snapshot["probes"]["probe"]["sources"][self.keys[0]]["segments"], 2)
        verify(self.root, json.loads(json.dumps(snapshot)))
        self.selected["c0001"]["proof"] = "new"
        write(self.home/"selected.json", self.selected)
        updated = capture(self.root)
        self.assertNotEqual(updated["versions"]["c0002"], snapshot["versions"]["c0002"])
        self.assertEqual(updated["residents"]["service.json"]["stale_pins"], ["c0001"])
        self.assertFalse(updated["heaps"][self.heap]["compatible"])
        with self.assertRaisesRegex(ValueError, "differs"):
            verify(self.root, snapshot)

    def test_rebuilt_digest_and_pin_coverage(self):
        summary = capture(self.root)
        probes = {k: dict(generation=k+"-new", count=2, keys_sha256=v["keys_sha256"])
                  for k, v in summary["probes"].items()}
        good = dict(resident="new", heap=self.heap, heap_sha256="f"*64, targets=2, pinned=1,
                    rechecked=1, replay="r", probes=probes, libraries=1,
                    selection_hash=summary["selection_hash"])
        def check(receipt):
            validate_rebuilt(summary, dict(status="reconstruction_verified", receipt=receipt))
        check(good)
        check(dict(good, heap=None, pinned=0, rechecked=2, heap_sha256=None))
        for change in (dict(heap_sha256="wrong"), dict(libraries=0), dict(selection_hash="wrong"),
                       dict(pinned=2, rechecked=0, replay=None), dict(probes={})):
            with self.assertRaises(ValueError):
                check(dict(good, **change))
        for change in (dict(generation="probe"), dict(keys_sha256=fingerprint(self.keys[::-1]))):
            bad = deepcopy(good)
            bad["probes"]["probe"].update(change)
            with self.assertRaisesRegex(ValueError, "Probe"):
                check(bad)

    def test_missing_witness_and_unsafe_input(self):
        lane = self.state / "probe"
        path = lane / ("a"*32) / "input"
        path.unlink()
        self.assertEqual(capture(self.root)["probes"]["probe"]["missing"], sorted(self.keys))
        path.symlink_to(self.home/"selected.json")
        with self.assertRaisesRegex(ValueError, "Unsafe Probe"):
            capture(self.root)

    def test_invalid_order_and_missing_parent(self):
        write(self.state/"probe/prefixes.json", dict(generation="old", keys=self.keys*2))
        with self.assertRaisesRegex(ValueError, "Invalid Probe"):
            capture(self.root)
        write(self.home/"selected.json", {"c0002": self.selected["c0002"]})
        with self.assertRaisesRegex(ValueError, "Missing selected import"):
            capture(self.root)
