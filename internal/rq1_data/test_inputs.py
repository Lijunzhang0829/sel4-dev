"""Tests on the prepared assets, including negative cases with no prover or network."""
import json
from pathlib import Path
import re
import tempfile
import unittest

from internal.rq1_data.render import render

ROOT = Path("reports/pm-internal/rq1-data")


class Inputs(unittest.TestCase):
    def test_coverage(self):
        for name in ("cisc","echronos","agent-hunt"):
            src = ROOT/"public"/name
            rows = json.loads((src/"benchmark.json").read_bytes())["contracts"]
            with tempfile.TemporaryDirectory() as tmp:
                proposal = Path(tmp)/"proofs.json"
                out = Path(tmp)/"new"
                proofs = {r["id"]:"dummy" for r in rows}
                proofs.pop(rows[-1]["id"])
                proposal.write_text(json.dumps(proofs))
                with self.assertRaises(ValueError):
                    render(src,proposal,out)
                self.assertFalse(out.exists())
                proofs["extra"]="dummy"
                proposal.write_text(json.dumps(proofs))
                with self.assertRaises(ValueError):
                    render(src,proposal,out)

    def test_hunt(self):
        src = ROOT/"public/agent-hunt"
        text = (src/"AlgTop.mg.in").read_text()
        statements = json.loads((src/"benchmark.json").read_bytes())["contracts"]
        raw = (ROOT/"private/initial.mg").read_text().split("Section AlgTop.")[1]
        self.assertEqual([c["name"] for c in statements],re.findall(r"(?m)^Theorem (\S+)",raw))
        self.assertEqual([c["bounty"] for c in statements],
                         list(map(int,re.findall(r"(?m)^\(\*\* Bounty (\d+)",raw))))
        self.assertEqual(text.count("(** RQ1 m"),393)
        self.assertFalse(re.search(r"(?m)^(Admitted|admit|Qed)\.",text))
        self.assertEqual(statements[-1]["name"],"ex85_3_covering_of_wedge_in_torus")
        self.assertNotIn("Answer:",text)

    def test_reconstruction(self):
        for name in ("echronos","cisc"):
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)/"filled"
                render(ROOT/"public"/name, ROOT/"private"/(name+"-reference.json"), out)
                tested = ROOT/"private"/(name+"-roundtrip")
                for p in out.rglob("*.thy"):
                    self.assertEqual(p.read_bytes(),(tested/p.relative_to(out)).read_bytes())
                    self.assertNotIn("(* RQ1 t",p.read_text())


if __name__=="__main__":
    unittest.main()
