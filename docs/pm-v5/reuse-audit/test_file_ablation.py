"""Offline regression tests for the frozen groups and file ablation staging."""
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

import hard_targets as hard
import prepare_file_ablation as prep


HERE = Path(__file__).resolve().parent
REPORTS = HERE.parents[2] / "reports"
RECEIPT = hard.load(HERE / "preparation.json")
BASE = REPORTS / RECEIPT["baseline"]


class Scoring(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stage = Path(tmp.name)
        log = self.stage / "log"
        (log / "cutoff").mkdir(parents=True)
        (log / "cutoff/selected.json").write_text("{}")
        (log / "integrity.json").write_text('{"projection_ok":true}')
        (log / "environment-manifest.json").write_text(json.dumps(
            dict(config=RECEIPT["config_reference"], image_digest=RECEIPT["image_reference"])))
        self.result = dict(selected_targets=0, model="gpt-6.3-astra", reasoning_effort="medium",
                           native_slots=4, agent_threads=6, budget_seconds=28800,
                           consumed_total_seconds=28800, started_at="1970-01-01T00:00:00+00:00",
                           status="budget_exhausted", log_integrity="ok")
        self.frozen = dict(benchmark_sha256=hard.BENCHMARK, ranking=[], groups={"test": ["a"]})
        self.events = [
            dict(event_type="selection_committed", event_id="1", utc_ns=3600*10**9, added=["a"],
                 removed=[], replaced=[], versions={"a":"v"}, job_id="x"),
            dict(event_type="selection_committed", event_id="2", utc_ns=3700*10**9, added=[],
                 removed=["a"], replaced=[], versions={}, job_id="y")
        ]

    def score(self):
        log = self.stage / "log"
        (log / "result.json").write_text(json.dumps(self.result))
        (log / "timeline.jsonl").write_text("".join(json.dumps(e)+"\n" for e in self.events))
        with patch.object(hard, "benchmark", return_value={"a": "demo"}):
            return hard.score(self.stage, self.frozen)

    def test_tracks_removal_instead_of_ever_passed(self):
        obj = self.score()
        self.assertEqual(obj["by_hour"]["1"]["test"], 1)
        self.assertEqual(obj["by_hour"]["2"]["test"], 0)
        self.assertEqual(obj["groups"]["test"]["missing"], ["a"])

    def test_partial_stop_exposes_only_elapsed_hours(self):
        self.result.update(status="quota_exhausted", consumed_total_seconds=4000)
        self.assertEqual(list(self.score()["by_hour"]), ["1"])

    def test_refuses_incompatible_timing_or_versions(self):
        self.result["consumed_seconds"] = 100
        with self.assertRaisesRegex(ValueError, "resumed"):
            self.score()
        self.result.pop("consumed_seconds")
        self.events.pop()
        with self.assertRaisesRegex(ValueError, "timeline versions"):
            self.score()
        self.events[0]["utc_ns"] = 28801 * 10**9
        with self.assertRaisesRegex(ValueError, "budget"):
            self.score()


@unittest.skipUnless((BASE / "manifest.json").is_file(), "Requires the local full-feature archive")
class FrozenExperiment(unittest.TestCase):
    def test_exact_stage_guards(self):
        with tempfile.TemporaryDirectory() as directory:
            group = Path(directory) / RECEIPT["stage"]
            self.assertEqual(prep.stage_arm(BASE, group), RECEIPT)
            self.assertEqual(prep.verify(BASE, group), RECEIPT)
            self.assertEqual(RECEIPT["manifest_changes"], ["task/CONTINUE.txt", "task/PROMPT.md"])
            self.assertFalse((group / "home-location").exists())
            self.assertFalse(any((group / "log").iterdir()))
            with self.assertRaises(FileExistsError):
                prep.stage_arm(BASE, group)
            (group / "work/board.py").write_text("drift")
            with self.assertRaisesRegex(ValueError, "non-protocol"):
                prep.verify(BASE, group)
            (group / "work/state/selection.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "unexpected files"):
                prep.verify(BASE, group)

    def test_baseline_reproduction(self):
        groups = hard.load(HERE / "historical_groups.json")
        self.assertEqual(hard.sha(HERE / "historical_groups.json"), RECEIPT["cohorts_sha256"])
        self.assertEqual(hard.score(BASE, groups, HERE / "evidence.json"), hard.load(HERE / "baseline_hard.json"))

    @unittest.skipUnless(all((REPORTS / r).exists() for r in hard.HISTORY), "Historical reports unavailable")
    def test_history_reproduction(self):
        self.assertEqual(hard.freeze(REPORTS), hard.load(HERE / "historical_groups.json"))
