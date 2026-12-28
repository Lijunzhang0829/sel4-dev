"""Read-only Arch suggestions for mistaken qualifiers and missing fact names."""
import json
import os
import unittest
from unittest.mock import patch

from . import test_workflow as fixture
from .work import foundation, prepare_facts


class FactAliases(unittest.TestCase):
    def setUp(self):
        fixture.Workflow.setUp(self)
        self.home.mkdir(parents=True, exist_ok=True)
        self.index = self.work / "state/foundation"
        self.version = "a"*64
        env = patch.dict(os.environ, PM_AGENT="caps", CODEX_THREAD_ID="one",
                         PM_ATTEMPT="attempt")
        env.start()
        self.addCleanup(env.stop)

        def export(path):
            path.write_text(
                "fact\tlocal.sameObjectAs_def\tsameObjectAs_def local.sameObjectAs_def\tA\n"
                "fact\tRetype_H.sameObjectAs_def\tRetype_H.sameObjectAs_def\tB\n"
                "fact\tArchRetype_H.ARM_H.sameObjectAs_def\tARM_H.sameObjectAs_def\tC\n"
                "fact\tArchMachine.ARM_H.live_def\tARM_H.live_def\tD\n"
                "constant\tBad.sameObjectAs_def\tBad.sameObjectAs_def\tbool\n"
                "fact\tList.map.simps\tmap.simps List.map.simps\tE\n"
                "fact\tList.rev.simps\trev.simps List.rev.simps\tF\n"
                "fact\tStruct.tcb.update_convs\ttcb.update_convs\tG\n"
                + "".join(f"fact\tP{i}.aux_def\tP{i}.aux_def\tT\n" for i in range(10))
                + "PM_EXPORT_DONE\n")
        prepare_facts.prepare(self.index, self.version, export)
        self.db, _ = foundation.active(self.index)
        self.addCleanup(self.db.close)

    def test_ambiguous_qualifiers_are_bounded_by_binding(self):
        result = foundation.hints(self.db, "Arch.sameObjectAs_def")
        self.assertTrue(result["namespace_ambiguous"])
        aliases = result["namespace_alternatives"]
        self.assertEqual(aliases, ["sameObjectAs_def", "ARM_H.sameObjectAs_def",
                                   "Retype_H.sameObjectAs_def"])
        self.assertEqual(len({foundation.resolve(self.db, a)["id"] for a in aliases}), 3)
        self.assertIsNone(foundation.resolve(self.db, "ArchRetype_H.ARM_H.sameObjectAs_def"))
        self.assertFalse(foundation.namespace_alternatives(self.db, "ARM_H.sameObjectAs_def"))
        self.assertEqual(len(foundation.namespace_alternatives(self.db, "Wrong.aux_def")), 6)

    def test_family_suffix_must_keep_the_owner(self):
        self.assertEqual(foundation.namespace_alternatives(self.db, "Arch.map.simps"), ["map.simps"])
        self.assertFalse(foundation.namespace_alternatives(self.db, "other.simps"))
        self.assertFalse(foundation.namespace_alternatives(self.db, "cte.update_convs"))

    def test_exact_live_resolution_still_precedes_new_namespace_hints(self):
        # Replace only the staged live backend. Never connect to a real service.
        (self.work/"live_facts.py").write_text(
            "def lookup(mode, name, **kw):\n"
            "    success = name == 'Arch.live_def'\n"
            "    return dict(backend='isabelle', status='finished' if success else 'error',\n"
            "                hits=[], bindings=[], publishable=False)\n")
        raw = fixture.Workflow.pm(self, "find", "--fact", "Arch.sameObjectAs_def",
                                  "--fact", "Arch.live_def", "--fact", "ARM_H.live_def")
        missed, live, exact = json.loads(raw)["results"]
        self.assertEqual(missed["status"], "error")
        self.assertFalse(missed["hits"])
        self.assertTrue(missed["namespace_ambiguous"])
        self.assertIn("ARM_H.sameObjectAs_def", missed["namespace_alternatives"])
        self.assertEqual((live["backend"], live["status"]), ("isabelle", "finished"))
        self.assertNotIn("namespace_alternatives", live)
        self.assertEqual(exact["status"], "indexed")
        self.assertEqual(exact["hits"][0]["name"], "ARM_H.live_def")
        trace = json.loads((self.work/"state/timeline.jsonl").read_text().splitlines()[-1])
        self.assertEqual(trace["observations"][0]["namespace_candidates"], 3)
