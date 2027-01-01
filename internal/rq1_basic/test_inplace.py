import hashlib
import json
from pathlib import Path
import unittest
from .contracts import plan
from .lean_inplace import BASE, normalize, render

ROOT=Path('reports/pm-internal/x86-lowering')
TASK=ROOT/'task'


class InPlace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spec=json.loads((TASK/'benchmark.json').read_bytes())

    def make(self,batch,**kw):
        return render(self.spec,plan(self.spec,normalize(batch)),task=TASK,**kw)

    def test_identity(self):
        files=self.make({'x0237':'rfl'})
        self.assertIn('by sorry /- x0079 -/', files['RulesExt'])
        self.assertNotIn('by sorry /- x0237 -/', files['CertBits'])
        self.assertEqual(sum(s.count('by sorry /- x') for s in files.values()),653)

    def test_batch_and_aux(self):
        files=self.make({'x0079':dict(proof='rfl',aux='theorem helper : True := by trivial',imports=[]),
                         'x0237':dict(proof='rfl',aux='',imports=['x0079'])})
        self.assertLess(files['RulesExt'].index('theorem helper'),files['RulesExt'].index('private theorem envGet_zero'))
        with self.assertRaises(ValueError):
            self.make({'x0079':'by sorry'})

    def test_query(self):
        files=self.make({'x0079':'rfl'},target='x0237',query='#check envGet')
        self.assertIn('#check envGet\nprivate theorem envGet_zero',files['CertBits'])

    def test_full_roundtrip(self):
        batch=json.loads((ROOT/'private/solutions.json').read_bytes())
        digests=json.loads((ROOT/'report.json').read_bytes())['original_sha256']
        files=self.make(batch)
        for m,source in files.items():
            self.assertEqual(hashlib.sha256(source.encode()).hexdigest(),digests[m+'.lean'])
