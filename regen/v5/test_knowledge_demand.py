"""Replay probe feedback with a tiny, read-only foundation snapshot."""
import json
from pathlib import Path
import tempfile
import unittest

from .work import foundation
from .work.knowledge_demand import analyze, base_hits


META = dict(probe_id="abc", probe_purpose="proof", body_started=True)
DONE = "PROBE_DONE abc\n"
ERROR = ('PROBE_ERROR Failed to finish proof (line 4 of "input"):\n'
         'goal (1 subgoal):\n 1. initContext = foo\n'
         'At command "by" (line 3 of "input")\n')


class Feedback(unittest.TestCase):
    def test_error_uses_command_line_and_masks_outer_syntax(self):
        body = ('lemma old: "True" by simp\n'
                'lemma here: ‹by = proof› (* lemma hidden: "oops" *)\n'
                'by (simp add: (* by *)\n foo_def) done\n'
                'lemma future: "False"')
        earlier = "proof (prove)\ngoal (1 subgoal):\n 1. stale\n"
        result = analyze(META, "error", body, earlier + ERROR + DONE + "initContext_def\n")
        self.assertEqual(result["kind"], "error")
        self.assertEqual(result["line"], 3)
        self.assertEqual(result["local"], "lemma here: ‹by = proof›")
        self.assertEqual(" ".join(result["command"].split()), "by (simp add: foo_def)")
        self.assertEqual(result["error"], "Failed to finish proof")
        self.assertEqual(result["symbols"], ["initContext", "foo"])
        self.assertNotIn("initContext_def", result["seen"])
        self.assertEqual(json.loads(json.dumps(result)), result)

    def test_ambiguous_command_and_live_location(self):
        body = 'lemma a: "True"\napply simp\nby simp by auto'
        self.assertEqual(analyze(META, "error", body, ERROR + DONE)["command"], "")
        active = dict(stage="body", index=2, name="apply", line=2, file_line=1)
        log = ERROR.partition("At command")[0] + DONE
        result = analyze(dict(META, active_command=active), "error", body, log)
        self.assertEqual((result["line"], result["command"]), (2, "apply simp"))

    def test_no_subgoals_is_a_diagnostic_only(self):
        log = "PROBE_ERROR Failed to apply proof method:\ngoal:\nNo subgoals!\n" + DONE
        result = analyze(META, "error", "apply simp", log)
        self.assertEqual(result["error"], "Failed to apply proof method\nNo subgoals!")
        self.assertFalse(result["actionable"])

    def test_only_final_partial_goal(self):
        log = ("proof (prove)\ngoal (1 subgoal):\n 1. before\n"
               "proof (state)\nthis: old_fact\ngoal (2 subgoals):\n"
               " 1. foo ?schematic \\<lambda> ab x\n 2. Arch.bar' foo\n")
        body = 'lemma current: "proof = apply"\napply simp\nprint_state'
        meta = dict(META, probe_purpose="helper", event_type="probe_finished")
        result = analyze(meta, "partial", body, log + DONE)
        self.assertEqual(result["symbols"], ["foo", "Arch.bar'"])
        self.assertEqual(result["local"], 'lemma current: "proof = apply"')
        self.assertEqual((result["line"], result["command"], result["error"]), (0, "", ""))
        self.assertFalse(analyze(meta, "partial", body, log + "proof (state)\n" + DONE)["actionable"])

    def test_no_advice_for_unrelated_or_incomplete_output(self):
        for status, extra in [("service_lost", {}), ("finished", {}), ("timeout", {}),
                              ("error", dict(ml_timeout=True)), ("error", dict(timeout_stage="body")),
                              ("error", dict(body_started=False)), ("error", dict(probe_purpose="query")),
                              ("error", dict(event_type="probe_started")),
                              ("error", dict(active_command=dict(stage="prefix")))]:
            with self.subTest(status=status, extra=extra):
                result = analyze(dict(META, **extra), status, "", ERROR + DONE)
                self.assertFalse(result["actionable"])
                self.assertFalse(result["goal"] or result["symbols"])
        for log in [ERROR, ERROR + "PROBE_DONE other\n", "PROBE_ERROR Timeout after 10s\n" + DONE,
                    ERROR.replace('"by"', '"thm"') + DONE, "PROBE_ERROR Outer syntax error\n" + DONE]:
            self.assertFalse(analyze(META, "error", "", log)["actionable"])
        self.assertFalse(analyze(META, "error", "PM_QUERY_V1 fact 1", ERROR + DONE)["actionable"])

    def test_bounded_fields(self):
        words = " ".join(f"name_{i}" for i in range(2000))
        body = f'lemma big: "{words}"\n\nby (simp add: {words})'
        log = ERROR.replace("initContext", words).replace("Failed", words) + DONE
        result = analyze(META, "error", body, log)
        self.assertEqual([len(result[k]) for k in ("goal", "command", "local", "error", "symbols", "seen")],
                         [2048, 512, 1024, 256, 64, 128])


class Suggestions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        export, index = Path(tmp.name)/"facts", Path(tmp.name)/"base.sqlite"
        export.write_text("fact\tHOL.and_def\tand_def HOL.and_def\tand\n"
                          "fact\tArch.foo_def\tfoo_def Arch.foo_def\tfoo\n"
                          "fact\tlocal.initContext_def\tinitContext_def local.initContext_def\tinitContext\n"
                          "fact\tList.foldl_def\tfoldl_def List.foldl_def\tfoldl\n"
                          "fact\tList.map.simps\tmap.simps List.map.simps\tmap\n"
                          "constant\tArch.unknown_def\tunknown_def\tconstant only\n"
                          "PM_EXPORT_DONE\n")
        foundation.build(export, index, "current")
        self.db = foundation.connect(index, "current")
        self.addCleanup(self.db.close)

    def test_exact_definitions_in_order_with_seen_and_duplicate_aliases(self):
        goal = "and Arch.foo unknown foldl List.foldl initContext foo"
        log = ERROR.replace("initContext = foo", goal) + DONE
        result = analyze(META, "error", "using foo_def", log)
        hits = base_hits(result, self.db, "current", 4)
        self.assertEqual([h["name"] for h in hits], ["List.foldl_def", "local.initContext_def"])
        self.assertEqual(hits[0]["reason"], "goal_definition")
        self.assertEqual(hits[0]["symbol"], "foldl")
        self.assertEqual(hits[0]["version"], "current")
        self.assertEqual(hits[0]["scope"], "arch")
        self.assertEqual(base_hits(result, self.db, "current", 1), hits[:1])
        self.assertEqual(base_hits(result, self.db, "current", 0), [])
        self.assertEqual(base_hits(result, None, None, 4), [])
        previous = "using " + " ".join(f"unrelated_{n}_def" for n in range(150))
        known = analyze(META, "error", previous + " Arch.foo_def", "List.foldl_def\ninitContext_def\n" + log)
        self.assertEqual(base_hits(known, self.db, "current", 4), [])

    def test_undefined_fact_exact_and_related_bindings_only(self):
        for name, expected, reason in [("foo_def", "Arch.foo_def", "undefined_fact"),
                                       ("map_def", "List.map.simps", "related_fact"),
                                       ("missing_foo", None, None)]:
            log = f'PROBE_ERROR Undefined fact: "{name}" (line 1 of "input")\n' + DONE
            result = analyze(META, "error", "using " + name, log)
            self.assertEqual((result["kind"], result["missing"]), ("undefined_fact", name))
            hits = base_hits(result, self.db, "current", 4)
            self.assertEqual([(h["canonical"], h["reason"]) for h in hits],
                             [(expected, reason)] if expected else [])
