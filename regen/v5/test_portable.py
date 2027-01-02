"""No model calls. Set RQ1_DATA for the four Isabelle fixtures."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from basic.core.workspace import verify
from basic.stage import MODULES, PROFILES, stage
from .portable.stage import prepare

HERE = Path(__file__).parent


class Portable(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def compare(self, key):
        data = os.getenv("RQ1_DATA")
        control = self.root / (key + "-control")
        stage(key, control, data)
        pair = self.root / key
        prepare(key, pair, data)
        verify(pair)
        verify(pair / "verifier")
        self.assertEqual((pair / "verifier/manifest.json").read_bytes(),
                         (control / "manifest.json").read_bytes())
        self.assertTrue(os.access(pair / "method/pm", os.X_OK))
        for name in ("head_order.py", "theory_graph.py", "head-order.json", "theory-plan.json"):
            self.assertFalse(list(pair.rglob(name)))
        for name in ("board.py", "proof_library.py", "assistance.py"):
            self.assertEqual((pair / "method" / name).read_bytes(),
                             (HERE / "work" / name).read_bytes())
        board = (pair / "method/board.py").read_text()
        self.assertNotIn("head-order.json", board)
        self.assertNotIn("planning_recommendation", board)

    def test_basic_modules(self):
        for key in MODULES:
            with self.subTest(key=key):
                self.compare(key)

    @unittest.skipUnless(os.getenv("RQ1_DATA"), "requires pinned inputs")
    def test_isabelle(self):
        for key in PROFILES:
            with self.subTest(key=key):
                self.compare(key)

    def test_atomic_failure(self):
        with self.assertRaises(ValueError):
            prepare("unknown", self.root / "missing")
        self.assertFalse((self.root / "missing").exists())

    @unittest.skipUnless(os.getenv("PM_TEST_PYTHON_IMAGE"), "requires local Python Docker image")
    def test_coq_board_without_kernel(self):
        # Real Basic CLI, small task fixture. No proof receipts are manufactured.
        (self.root / "base").mkdir()
        task = self.root / "task"
        task.mkdir()
        contracts = [dict(id=k, name=k, statement=f"Lemma {k} : True.")
                     for k in ("alpha", "beta")]
        (task / "benchmark.json").write_text(json.dumps(
            dict(format="coq-sekvm-v1", contracts=contracts)))
        for name in ("head-order.json", "theory-plan.json"):
            (task / name).write_text("must not be read")
        pair = self.root / "pair"
        prepare("coq", pair)
        subprocess.run(["bash", HERE / "portable/run.sh", pair], check=True,
                       env=dict(os.environ, IMAGE=os.environ["PM_TEST_PYTHON_IMAGE"],
                                DATASET=str(self.root), PM_MAX_AGENTS="2"),
                       text=True, input="""
pm plan main helper
if pm join extra; then exit 1; fi
pm need helper beta alpha dependency
pm tasks main | python3 -c 'import json,sys; assert json.load(sys.stdin)[0]["requested_by"]==["beta"]'
pm find alpha --receipt | python3 -c 'import json,sys; assert json.load(sys.stdin)["result"][0]["id"]=="alpha"'
PM_AGENT=main pm assist create beta main subgoal
echo 'exact I.' >files/test
PM_AGENT=main pm assist complete a3 files/test
PM_AGENT=helper pm assist integrate a3 reviewed
if pm accept 00000000000000000000000000000000; then exit 1; fi
test "$(pm export)" = '{}'
test "$(./pm export)" = '{}'
""")
        verify(pair)
