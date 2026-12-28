import json
from pathlib import Path
import tempfile
import unittest

from .campaign_profile import summarize


class Profile(unittest.TestCase):
    def test_step_flag_shadow_replay(self):
        from .replay_probe import shadow, fingerprint
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = "a"*32
            folder = root/"work/state/probe"/token
            folder.mkdir(parents=True)
            (root/"log").mkdir()
            event = dict(event_type="probe_queued", lane="probe", probe_id=token,
                         utc_ns=1, request_hash=fingerprint(["0", [], "body"]))
            for flag, enabled in [("S", False), ("s", True), ("s", False), ("S", True)]:
                event["step_cache"] = enabled
                (folder/"input").write_text(token+flag+"0body")
                (root/"log/timeline.jsonl").write_text(json.dumps(event)+chr(10))
                if flag.islower() == enabled:
                    self.assertEqual(shadow(root)["policies"]["A"]["requests"], 1)
                else:
                    with self.assertRaises(ValueError):
                        shadow(root)

    def test_resume_ignores_gap_and_duplicate_and_torn_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'log/metrics').mkdir(parents=True)
            (root/'work/state').mkdir(parents=True)
            (root/'task').mkdir()
            (root/'task/benchmark.json').write_text('{"contracts":[{"id":"c"},{"id":"u"}]}')
            status = dict(started_at='1970-01-01T01:00:00+00:00',
                          original_started_at='1970-01-01T00:00:00+00:00',
                          consumed_seconds=1800, remaining_seconds=10, budget_seconds=1900,
                          selected_targets=1, agent_threads=2, native_slots=1, status='running')
            (root/'log/status.json').write_text(json.dumps(status))
            rows = [dict(kind='response_usage', response_id=str(t), timestamp=t,
                         thread_id='t', usage=dict(input_tokens=t)) for t in [10,10,2200,3600,3690]]
            (root/'log/metrics/events.jsonl').write_text(''.join(json.dumps(e)+'\n' for e in rows)+'{')
            events = [dict(event_type='selection_committed',utc_ns=3601*10**9,added=['c'],removed=[])]
            events.append(dict(event_type='probe_finished', utc_ns=10**9, logical_target='u',
                               probe_purpose='proof', step_cache=True, commands_total=5, commands_resumed=3,
                               status='error', seconds=3.15))
            for t in [1, 2, 3601]:
                events.append(dict(event_type='gate_acquired',gate_id=str(t),slot=1,utc_ns=t*10**9))
            (root/'work/state/timeline.jsonl').write_text(''.join(json.dumps(e)+'\n' for e in events))
            with (root/'work/state/timeline.jsonl').open('a') as f:
                print(json.dumps(dict(event_type='job_submitted',utc_ns=1799*10**9,job_id='j')),file=f)
                print(json.dumps(dict(event_type='resident_started',utc_ns=3601*10**9,job_id='j')),file=f)
            profile = summarize(root)
            self.assertEqual(profile['timings']['submission_to_execution']['maximum'],2)
            self.assertEqual(profile['probe']['short']['commands_resumed'],3)
            self.assertEqual(profile['probe']['short']['step_hits'],1)
            self.assertEqual(profile['responses'],2)
            self.assertEqual(set(profile['unresolved']), {'u'})
            self.assertEqual(profile['unresolved']['u']['probe_proof'], 1)
            self.assertEqual(profile['p95'],3600)
            self.assertEqual([row['selected'] for row in profile['half_hours']], [0,1])
            self.assertEqual([row['max_gate_at_event'] for row in profile['half_hours']], [1,1])
