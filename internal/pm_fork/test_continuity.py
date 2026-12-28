import json
import unittest
from .continuity import prefix


class Boundary(unittest.TestCase):
    def test_only_reconstruction_allowed(self):
        original = b'{"event_type":"peer_exchange"}\n'
        restart = b'{"event_type":"container_restarted"}\n'
        def with_tail(**fields):
            tail = json.dumps(dict(event_type="probe_finished", **fields)).encode()
            return prefix(original, original+restart+tail)
        rows, counts = with_tail(agent_id="reconstruction", probe_purpose="diagnostic")
        self.assertEqual(counts["probe_finished"], 1)
        self.assertEqual(len(rows), 1)
        with self.assertRaises(ValueError):
            with_tail(agent_id="helper", probe_purpose="proof")
        with self.assertRaises(ValueError):
            prefix(original, original+restart+original)
        with self.assertRaises(ValueError):
            prefix(original, restart+original)
