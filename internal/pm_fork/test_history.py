import json
from pathlib import Path
import tempfile
import unittest

from internal.pm_fork import history


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def append(path, **fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        print(json.dumps(fields), file=stream)


class History(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.timeline = self.root / "work/state/timeline.jsonl"
        self.origin = "1970-01-01T00:00:00+00:00"
        self.restart = "1970-01-01T01:00:00+00:00"
        self.status = dict(run_id="r", original_started_at=self.origin,
                           started_at=self.restart, consumed_seconds=10,
                           budget_seconds=60, remaining_seconds=40)
        write(self.root / "log/status.json", self.status)
        write(self.root / "task/benchmark.json", dict(contracts=[dict(id="a"), dict(id="b")]))
        self.a = dict(imports=[], proof="old")
        self.b = dict(imports=["a"], proof="later")
        self.new = dict(imports=[], proof="replacement")
        self.commit(1, 5, {}, {"a": self.a}, ["a"])
        self.commit(2, 3601, {"a": self.a}, {"a": self.a, "b": self.b}, ["b"], partial=True)
        self.commit(3, 3602, {"a": self.a, "b": self.b}, {"a": self.new}, ["a"])
        write(self.root / "work/state/refine/selected.json", dict(a=self.new))

    def commit(self, seq, instant, before, after, changed, partial=False):
        run = f"{seq:032x}"
        write(self.root / "work/state/refine/runs" / run / "manifest.json", dict(inputs=after))
        append(self.timeline, event_type="native_finished", native_run_id=run, campaign_id="r",
               utc_ns=instant*history.NS-1, status="partial" if partial else "passed",
               target_ids=changed, verified=changed, operation="check-batch")
        append(self.timeline, event_type="selection_committed", native_run_id=run,
               utc_ns=instant*history.NS, tx_id=run, campaign_id="r", selection_seq=seq,
               versions={key: history._fingerprint(after[key]) for key in changed},
               removed=list(before.keys()-after.keys()), before=history._fingerprint(before),
               after=history._fingerprint(after))

    def test_point_never_uses_future_or_final_selection(self):
        (self.root / "work/state/refine/runs" / f"{3:032x}" / "manifest.json").unlink()
        self.assertEqual(history.project(self.root, 4)["selected_count"], 0)
        early = history.project(self.root, "00:00:10", include_selection=True)
        self.assertEqual(early["selected"], dict(a=self.a))
        self.assertNotIn("replacement", json.dumps(early))
        mid = history.project(self.root, 11, include_selection=True)
        self.assertEqual(mid["selected"], dict(a=self.a, b=self.b))
        with self.assertRaises(FileNotFoundError):
            history.project(self.root, 12)

    def test_replacement_and_removal(self):
        self.assertEqual(history.project(self.root, 12, include_selection=True)["selected"],
                         dict(a=self.new))
        self.assertNotIn("selected", history.project(self.root, 12))
        report = history.compare(self.root, self.root, 11, 12)
        self.assertTrue(report["same_start_selection"])
        self.assertEqual(report["left"]["net"], -1)
        self.assertEqual(report["right"]["events"]["selection_committed"], 1)
        self.assertEqual(report["net_delta_right_minus_left"], 0)

    def test_recovery_charged_idle_excluded(self):
        self.status.update(segments=[[self.origin, 0], ["1970-01-01T00:30:00Z", 8],
                                     [self.restart, 10]])
        write(self.root / "log/status.json", self.status)
        metrics = self.root / "log/metrics/events.jsonl"
        for when, key in [(5, "start"), (22, "gap"), (1801, "recovery"),
                          (1801, "recovery"), (3599, "gap-2"), (3600, "end"), (3601, "future")]:
            append(metrics, kind="response_usage", timestamp=when, response_id=key,
                   usage=dict(input_tokens=10, output_tokens=5))
        summary = history.compare(self.root, self.root, 5, 10)["left"]
        self.assertEqual(summary["recorded_usage"]["input_tokens"], 20)
        self.assertEqual(summary["recorded_usage"]["responses"], 2)
        self.assertEqual(summary["initial_count"], 1)

    def test_rejects_tampering_and_missing_check(self):
        path = self.root / "work/state/refine/runs" / f"{2:032x}" / "manifest.json"
        write(path, dict(inputs={"b": self.new}))
        with self.assertRaisesRegex(ValueError, "Changed historical input"):
            history.project(self.root, 11)
        self.timeline.write_text(self.timeline.read_text().split("\n", 1)[1])
        with self.assertRaisesRegex(ValueError, "Missing earlier successful check"):
            history.project(self.root, 5)

    def test_rejects_invalid_window(self):
        for value in ("00:60:00", "0:05", -1, 21):
            with self.assertRaises(ValueError):
                history.project(self.root, value)
        with self.assertRaises(ValueError):
            history.compare(self.root, self.root, 12, 11)

    def test_check_timestamp_and_dependency_versions(self):
        path = self.root / "work/state/refine/runs" / f"{2:032x}" / "manifest.json"
        write(path, dict(inputs={"a": self.new, "b": self.b}))
        with self.assertRaisesRegex(ValueError, "import version"):
            history.project(self.root, 11)
        events = self.timeline.read_text().splitlines()
        e = json.loads(events[0])
        e["utc_ns"] += 2
        events[0] = json.dumps(e)
        self.timeline.write_text("\n".join(events) + "\n")
        with self.assertRaisesRegex(ValueError, "Missing earlier successful check"):
            history.project(self.root, 10)


if __name__ == "__main__":
    unittest.main()
