import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from .__main__ import prepare
from .base import sources


class Split(unittest.TestCase):
    def test_same_verifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "input.json"
            source.write_text(json.dumps({"contracts": [dict(id="c0001", name="demo", context=[],
                                                           statement='lemma demo: "True"')]}))
            def stage(name):
                prepare(source, root/name, harness=name)
                manifest = json.loads((root/name/"manifest.json").read_bytes())
                for key, value in manifest.items():
                    self.assertEqual(hashlib.sha256((root/name/key).read_bytes()).hexdigest(), value)
                return manifest

            basic, full = stage("basic"), stage("proofmason")
            self.assertEqual({k for k in basic if basic[k] == full.get(k)},
                             {dest for dest, src in sources()} | {"task/benchmark.json"})
            self.assertEqual(basic.keys()-full.keys(), {"task/verification-only"})
            self.assertIn("work/reuse_extension.py", full.keys()-basic.keys())
            self.assertNotIn("work/head_order.py", full)
            self.assertNotIn("head-order.json", (root/"proofmason/work/board.py").read_text())
            for option in ("agent_plan", "theory_plan"):
                with self.assertRaises(ValueError):
                    prepare(source, root/"bad", harness="basic", **{option:root})
                self.assertFalse((root/"bad").exists())
