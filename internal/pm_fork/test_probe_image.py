"""Offline contracts for the internal Probe heap adapter."""

from pathlib import Path
import unittest

from .probe_image import restore_ml, save_ml


PROBE = (Path(__file__).resolve().parents[2] / "regen/v5/work/probe.ML").read_text()


class ProbeImageTests(unittest.TestCase):
    def test_save_publishes_states_after_server_stops(self):
        script = save_ml(PROBE)
        self.assertIn("structure PM_Probe_Seed", script)
        self.assertLess(script.index('writeln "PROBE_READY"; loop ();'),
                        script.index('getenv "PM_HOT_COUNT"'))
        self.assertIn("wanted <= length (!cache)", script)
        self.assertLess(script.index("cache := take wanted (!cache)"),
                        script.index("in (base, arch, cache) end"))
        self.assertIn("val cache = Unsynchronized.ref", script)
        self.assertNotIn("ML_Heap.save_child", script)

    def test_restore_rebinds_roots_and_starts_new_server(self):
        script = restore_ml(PROBE)
        self.assertIn("val (base, arch, cache) = PM_Probe_Seed.states", script)
        self.assertNotIn("val cache = Unsynchronized.ref", script)
        self.assertNotIn('run "context begin interpretation Arch ."', script)
        self.assertIn("val steps = Unsynchronized.ref", script)
        self.assertIn('File.write (Path.explode "loaded") checker', script)
        self.assertIn("PROBE_HEAP_LOADED ", script)

    def test_misses_blocked_before_lru_update_and_replay(self):
        script = restore_ml(PROBE)
        guard = script.index("if depth < total - 1 andalso")
        self.assertLess(script.index("fold best (!cache) root"), guard)
        self.assertLess(guard, script.index("remember prefix depth state owner"))
        self.assertLess(guard, script.index("val next = timed piece st"))
        self.assertIn('val generation = getenv "PM_CHECKER"', script)
        self.assertIn('try File.read (Path.explode "hot-verified") <> SOME generation', script)
        self.assertNotIn("hot-verified", save_ml(PROBE))

    def test_unsupported_server_fails_closed(self):
        for transform in (save_ml, restore_ml):
            for source in (PROBE + PROBE, PROBE.replace("fold best", "fold choose"),
                           PROBE.replace("val cache =", "val lru ="), PROBE[:-8]):
                with self.subTest(transform=transform), self.assertRaises(ValueError):
                    transform(source)
