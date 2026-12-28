"""Foundation artifacts are recomputable search projections, never check receipts."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from .work import prepare_facts as prepare


class PrepareFacts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.seed = self.root / "seed"
        self.current = self.root / "current"
        self.key = "e" * 64
        self.exports = 0

    def export(self, tsv):
        self.exports += 1
        tsv.write_text("fact\tBase.demo\tdemo Base.demo\tTrue\nPM_EXPORT_DONE\n")

    def test_content_identity(self):
        assets = self.root / "assets"
        image = "sha256:" + "a" * 64
        files = ("semantic-base/ROOT", "semantic-base/A.thy", "heaps/ml/Semantic_Base",
                 "heaps/ml/HOL", "isabelle/bin/isabelle")
        for rel in files:
            p = assets / rel
            p.parent.mkdir(exist_ok=True, parents=True)
            p.write_text("source")
        env = prepare.environment(assets, image)
        assets = assets.rename(self.root / "remount")
        self.assertEqual(prepare.environment(assets, image), env)
        self.assertNotEqual(prepare.environment(assets, "sha256:" + "b" * 64), env)
        self.assertNotEqual(prepare.environment(assets, None), prepare.environment(assets, None))
        for rel in files:
            (assets / rel).write_text("change")
            self.assertNotEqual(prepare.environment(assets, image), env)
            (assets / rel).write_text("source")
        (assets / "heaps/ml/Semantic_Base").unlink()
        with self.assertRaises(ValueError):
            prepare.environment(assets, image)

    def test_local_seed_and_corruption(self):
        source, meta = prepare.prepare(self.seed, self.key, self.export)
        self.assertEqual(source, "export")
        def initialize():
            return prepare.prepare(self.current, self.key, self.export, self.seed)
        self.assertEqual(initialize(), ("seed", meta))
        self.assertEqual(initialize(), ("local", meta))
        db = self.current / prepare.DB
        db.chmod(0o644)
        with db.open("r+b") as stream:
            stream.write(b"X")
        self.assertEqual(initialize(), ("seed", meta))
        self.assertEqual(self.exports, 1)
        (self.current / prepare.META).unlink()
        (self.seed / prepare.META).unlink()
        self.assertEqual(initialize()[0], "export")
        self.assertEqual(self.exports, 2)

    def test_environment_checked_inside_sqlite_and_before_copy(self):
        wrong = "b" * 64
        _, old = prepare.prepare(self.seed, wrong, self.export)
        self.assertIsNone(prepare.verified(self.seed, self.key))
        pointer = self.seed / prepare.META
        pointer.chmod(0o644)
        pointer.write_text(json.dumps({**old, "environment": self.key}))
        source, meta = prepare.prepare(self.current, self.key, self.export, self.seed)
        self.assertEqual(source, "export")
        self.assertEqual(meta["environment"], self.key)
        self.assertEqual(self.exports, 2)

    def test_no_partial_activation(self):
        _, old = prepare.prepare(self.current, self.key, self.export)
        with self.assertRaises(ValueError):
            prepare.prepare(self.current, "a" * 64, lambda tsv: tsv.write_text("fact\tX\tX\tTrue\n"))
        self.assertEqual(prepare.verified(self.current, self.key), old)
        self.assertIsNone(prepare.verified(self.current, "a" * 64))

    def test_checker_uses_existing_native_gate(self):
        with patch.object(prepare.subprocess, "run") as run:
            prepare.native_export(self.root / "facts.tsv")
        args, kwargs = run.call_args
        self.assertEqual(args[0][:2], ["/task/bin/isabelle", "process"])
        self.assertEqual(kwargs["env"]["PM_SERVICE"], "probe-index")
        self.assertEqual(kwargs["env"]["PM_FACT_EXPORT"], str(self.root / "facts.tsv"))

    def test_offline_export_mounts_only_frozen_inputs_and_temporary_files(self):
        assets = self.root / "assets"
        for sub in ("isabelle", "l4v", "semantic-base", "heaps"):
            (assets / sub).mkdir(parents=True)
        image = "sha256:" + "a" * 64

        def isolated(args, **kwargs):
            self.assertEqual(args[args.index("--network") + 1], "none")
            self.assertEqual(args[-4], image)
            mounts = [args[i + 1].split(":") for i, arg in enumerate(args) if arg == "-v"]
            self.assertEqual([name for _, name, mode in mounts if mode == "rw"], ["/export"])
            self.assertEqual({Path(src) for src, _, mode in mounts if mode == "ro"},
                             {*assets.iterdir(), self.root / "code"})
            self.export(self.root / "output/facts.tsv")

        with patch.object(prepare.subprocess, "run", side_effect=isolated):
            prepare.isolated_export(self.root / "facts.tsv", assets, image)
        self.assertTrue((self.root / "facts.tsv").read_text().endswith("PM_EXPORT_DONE\n"))
