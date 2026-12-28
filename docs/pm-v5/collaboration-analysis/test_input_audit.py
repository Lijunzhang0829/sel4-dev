"""Regression tests of the offline input audit."""
from types import SimpleNamespace
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from hashlib import sha256

from input_audit import matching_copies, matched_prefix, prior_files, search_gap, stages, visible


class Evidence(unittest.TestCase):
    def test_render_header_alone_is_insufficient(self):
        a = 'theory Goal_c0001\nimports Base\nlemma alpha: "True"\nby simp\n'
        b = a.replace("c0001","c0002").replace("alpha","beta")
        expected = {"c0001":a, "c0002":b}
        self.assertEqual(matched_prefix("log\n"+a+b,expected),
                         {"c0001":{"alpha"}, "c0002":{"beta"}})
        self.assertFalse(matched_prefix(a.replace("Base","Other"),expected))
        self.assertFalse(matched_prefix(a.split("lemma")[0]+b, expected).get("c0001"))

    def test_boundaries_and_first_mention(self):
        row = dict(provider="p",start=10,end=30)
        names, lines = {"n"},{"n":{"lemma n:"}}
        out = dict(kind="output",t=20,start=19,names=names,shows={"p"},renders={"p"},
                   prefix={"p":names},lines=lines["n"],declarations=names)
        def run(*events):
            return visible(row,events,names,lines)
        self.assertEqual(run(dict(out,t=30)),set())
        self.assertEqual(run(dict(out,t=9,start=8)),{"prepublication_line"})
        self.assertIn("prefix_before_exec_mention",run(out))
        self.assertNotIn("prefix_before_exec_mention",run(out,dict(kind="input",t=12,names=names)))

    def test_same_bytes_prior_transfer(self):
        event = dict(event_type="proof_file", file_hash="h", agent_id="p",action="offer")
        read = dict(event, agent_id="c", thread_id="s", action="read")
        m = SimpleNamespace(events=[event,read],files={"h":b"lemma x: True"})
        def test(thread="s",end=3,producer="p",body="lemma x: True"):
            return prior_files(m,thread,producer,"c",2,end,body,{"x"})
        self.assertIn("paired_prepublication_file",test())
        self.assertFalse(test(thread="other"))
        self.assertFalse(test(producer="q"))
        self.assertFalse(test(end=1))
        self.assertFalse(test(body="lemma x: False"))

    def test_local_copies_require_matching_path_and_bytes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            body = b"theory Goal_c0001\nlemma n: True\n"
            expected = {sha256(body).hexdigest():"c0001"}
            rows = ["selection:lemma n: True"]
            (root/"selection").write_bytes(body)
            self.assertEqual(matching_copies(root,rows,expected),{("c0001","n")})
            (root/"selection").write_bytes(body+b"end")
            self.assertFalse(matching_copies(root,rows,expected))
            self.assertFalse(matching_copies(root,["../selection:lemma n: True"],expected))

    def test_count_once_per_goal(self):
        rows = [dict(target="a",flags=["in_window_find","exact_line"]),
                dict(target="a",flags=["target_provider_hit","other_target"]),
                dict(target="b",flags=[])]
        self.assertEqual(stages(rows),{"other_target":1,"unresolved":1})
        self.assertEqual(search_gap(rows),{"target_provider_hit":1,"no_find":1})


if __name__ == "__main__":
    unittest.main()
