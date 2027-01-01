"""Fast local tests, no Coq binaries or private materials needed."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import coq_backend as b
from contracts import plan
from partial import verify


def item(proof="trivial.", deps=None):
    return dict(aux="", proof=proof, imports=deps or [])


class CoqTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        self.file=root/"T.v"
        self.file.write_text("Section S.\n(* PM:s1 *)\n(* PM:s2 *)\nEnd S.\n")
        self.spec=dict(contracts=[
            dict(id="s1",name="x",statement="Lemma x : True.",file="T.v",line=2),
            dict(id="s2",name="y",statement="Lemma y : True.",file="T.v",line=3)],
            templates={"T.v": b.sha(self.file)})
        mock=patch.object(b,"TASK",root)
        mock.start()
        self.addCleanup(mock.stop)

    def test_no_assumed_goals(self):
        src=b.sources(self.spec,plan(self.spec,{"s2":item()}))["T.v"]
        self.assertNotIn("Lemma x",src)
        self.assertNotIn("Admitted",src)
        self.assertEqual(src.count("Qed."),1)

    def test_invalid_source(self):
        for text in ("admit.","Abort. Axiom fake: False.", "exact_no_check I.",
                     "idtac. Qed. Lemma other: True.", "(*", "give_up."):
            with self.subTest(text=text),self.assertRaises(ValueError):
                b.tactics(text)
        with self.assertRaises(ValueError):
            b.auxiliary("Lemma pm_a : True. Proof. admit. Qed.")
        b.auxiliary("Lemma pm_a : True. Proof. trivial. Qed.")

    def test_integrity(self):
        ordered=plan(self.spec,{"s1":item()})
        self.file.write_text("changed")
        with self.assertRaises(ValueError):
            b.sources(self.spec,ordered)

    def test_base(self):
        spec=dict(base={"T.v":b.sha(self.file)},toolchain="8.16.1")
        with patch.object(b,"BASE",self.file.parent),patch.object(
                b.subprocess,"check_output",return_value="8.16.1 4.13.1"):
            b.validate_base(spec)
            self.file.write_text("changed")
            with self.assertRaises(ValueError):
                b.validate_base(spec)

    def test_dependency(self):
        with self.assertRaises(ValueError):
            plan(self.spec,{"s2":item(deps=["s1"])})
        with self.assertRaises(ValueError):
            b.sources(self.spec,plan(self.spec,{"s1":item(deps=["s2"]),"s2":item()}))

    def test_cache(self):
        with patch.object(b,"validate_base"),patch.object(b,"compile_one",return_value="") as check:
            w=b.Worker(self.spec)
            a={"s1":item(),"s2":item("exact x.",["s1"])}
            self.assertEqual(w.run(plan(self.spec,a))["reuse"],0)
            self.assertEqual(w.run(plan(self.spec,a))["reuse"],1)
            a["s1"]=item("exact I.")
            self.assertEqual(w.run(plan(self.spec,a))["reuse"],0)
            self.assertEqual(check.call_count,2)

    def test_resume(self):
        a={"s1":item(),"s2":item()}
        receipts=[]
        def slow(seq):
            if len(seq)>1:
                raise TimeoutError()
        with self.assertRaises(TimeoutError):
            verify(self.spec,{},a,slow,receipts.append,size=1)
        last=receipts[-1]
        self.assertEqual(last["pending"],["s2"])
        ok,errors=verify(self.spec,{},a,lambda seq: None,receipts.append,last)
        self.assertEqual((ok,errors),(a,{}))
        with self.assertRaises(ValueError):
            verify(self.spec,{},dict(a,s2=item("exact I.")),slow,receipts.append,last)


if __name__=="__main__":
    unittest.main()
