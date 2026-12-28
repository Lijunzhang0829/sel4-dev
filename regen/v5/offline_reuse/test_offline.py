"""Offline invariants; no dependency on a model account or Isabelle process."""
from pathlib import Path
import json
import tempfile
import unittest

from policy import shortlist
from exposure import select
from confirm import validations
from prepare import fp, request, obtains_names
from queue_replay import simulate
from score import parse, controls_failed, candidates, SUCCESS, CHANGED, compare


class Replay(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.log = self.path/"probe.log"

    def test_frozen_request(self):
        rid = "0"*32
        prefix = 'lemma a: "True" by simp\n'
        body = 'lemma b: "True"'
        target = self.path/"work/state/probe"/rid/"input"
        target.parent.mkdir(parents=True)
        original = rid+"s0"+prefix+chr(1)+body
        target.write_text(original)
        q = dict(probe_id=rid,lane="probe",request_hash=fp(["0",[prefix],body]),prefix_hashes=[fp(prefix)])
        self.assertEqual(request(self.path,q), ("0",[prefix],body))
        target.write_text(original+" by simp")
        with self.assertRaisesRegex(ValueError,"invalid input"):
            request(self.path,q)
        q["probe_id"]="../x"
        with self.assertRaisesRegex(ValueError,"bad ID"):
            request(self.path,q)

    def test_header_ignores_proof_and_ambiguity(self):
        p = "lemma a: obtains x where P\nproof\nlemma b: shows X\nproof\nobtains y\n"
        self.assertEqual(obtains_names([p]),["a"])
        self.assertEqual(obtains_names([p,p]),[])

    def test_no_gain_with_unknown_control(self):
        t = {"rule:a":["closed",0,0,1],"subst:b":["residual",1,2,1],
             "simp":["timeout",0,0,1],"local":["failed",0,0,1]}
        self.assertFalse(controls_failed(dict(trials=t)))
        self.assertEqual(candidates(dict(trials=t),SUCCESS),{"a"})
        self.assertEqual(candidates(dict(trials=t),CHANGED),{"a","b"})
        t["simp"][0]="residual"
        self.assertTrue(controls_failed(dict(trials=t)))
        t["simp"][0]="other"
        self.assertFalse(controls_failed(dict(trials=t)))

    def test_partial_native_log_rejected(self):
        self.log.write_text("PM_READY\nPM_STATE x 2 17 0 0 0\n")
        with self.assertRaisesRegex(ValueError,"Incomplete"):
            parse([self.log])
        self.log.write_text("PM_STATE x 1 11 0 0 0\nPM_FIN x 9\nPM_FIN x 10\nPM_END\n")
        with self.assertRaisesRegex(ValueError,'duplicate'):
            parse([self.log])

    def test_completed_top_three_retained_on_timeout(self):
        self.log.write_text("PM_LOAD x 230\nPM_STATE x 1 10 5 5 2\nPM_RANK x 3 1200\n"
                            "PM_SKIP x exception\nTimeout after 4.001s\nPM_END\n")
        engine,_=parse([self.log])
        self.assertEqual(engine["x"]["status"],"skip_timeout")
        doc=compare([{"id":"x"}],dict(methods=engine,commands=engine),{},
                    dict(high_probe=[],both=[]))
        self.assertEqual(doc["engines"]["methods"]["top3_but_not_all"],1)
        self.assertEqual(doc["engines"]["methods"]["matched_assessment"]["n"],0)

    def test_pressure_uses_gaps_and_does_not_cross_lanes(self):
        q = {"a":[(0,2000,"x"),(3000,4000,"y"),(5000,8000,"z")],"b":[(0,6000,"w")]}
        self.assertEqual(simulate(q,{})["delayed"],0)
        r=simulate(q,{"x":2})
        self.assertEqual(r["delayed"],1)
        with self.assertRaises(ValueError):
            simulate(q,{"other":1})
        with self.assertRaises(ValueError):
            simulate({"x":[(0,2,"x"),(1,2,"y")]},{})

    def test_validation_requires_a_unique_result_per_script(self):
        (self.path/"confirm.json").write_text('{"00001":{},"00002":{}}')
        log = self.path/"confirm.log"
        head = "PM_VALIDATE 00001 theory 0.001\n"
        log.write_text(head+"PM_END\n")
        with self.assertRaisesRegex(ValueError,"incomplete"):
            validations(self.path,"confirm")
        log.write_text(head+head+"PM_END\n")
        with self.assertRaisesRegex(ValueError,"duplicated"):
            validations(self.path,"confirm")
        log.write_text(head+"PM_VALIDATE 00002 error 0.012\nPM_END\n")
        self.assertEqual(validations(self.path,"confirm")["00002"]["result"],"error")

    def test_rewrite_not_rejected_by_direct_screen(self):
        facts={"elim":[1,1,0,1],"rewrite":[2,0,5,0]}
        self.assertEqual(shortlist(facts,"original",set()),["elim","rewrite"])
        self.assertEqual(shortlist(facts,"direct_only",set()),["elim"])
        self.assertEqual(shortlist(facts,"overlap",set()),["rewrite","elim"])
        self.assertEqual(shortlist(facts,"skip_obtains",{"elim"}),["rewrite"])

    def test_exposure_intersects_actual_declarations(self):
        base=self.path/"inputs"
        lane=base/"0"
        lane.mkdir(parents=True)
        (lane/"00001.input").write_text("proof state")
        (lane/"00001.names").write_text("a\nb\nc")
        row=dict(id="00001",kind="partial",lane=0,prior_in_closure=["a","d"],
                 read_exact_library_prefix=["b","z"])
        other=dict(row,id="00002",kind="cut")
        (base/"index.json").write_text(json.dumps({"rows":[row,other]}))
        select(self.path)
        self.assertEqual((self.path/"exposed/index").read_text(),"00001")
        self.assertEqual((self.path/"exposed/00001.names").read_text(),"a\nb")


if __name__=="__main__":
    unittest.main()
