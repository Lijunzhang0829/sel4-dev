import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from .stage import DEFAULT, PROFILES, spec_for, stage
from .verify_stage import verify

DATA = DEFAULT/'rq1-data'


class AdapterTests(unittest.TestCase):
    def test_preserve(self):
        total = 0
        for name, profile in PROFILES.items():
            src, spec = spec_for(name,DATA)
            rows=spec['contracts']
            total += len(rows)
            for old,row in zip(json.loads(src.read_bytes())['contracts'],rows,strict=True):
                for k,v in old.items():
                    self.assertEqual(row[k],v)
                self.assertIn(row['import'],spec['profile']['imports'])
            self.assertEqual(profile['count'],len(rows))
        self.assertEqual(total,938)

    def test_special(self):
        rows=spec_for('echronos',DATA)[1]['contracts']
        self.assertEqual(sum(r['anonymous'] for r in rows),18)
        self.assertEqual(sum(r['command']=='schematic_goal' for r in rows),4)
        rows=spec_for('cisc',DATA)[1]['contracts']
        self.assertEqual([(r['id'],r['requires']) for r in rows if 'requires' in r],
                         [('t0051',['t0050'])])

    def test_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            out=root/'stage'
            stage('cisc',out)
            verify(out,'cisc')
            with self.assertRaises(ValueError):
                verify(out,'echronos')
            gate=(out/'task/bin/isabelle').read_text()
            heap=root/'heaps/platform/Semantic_Base'
            heap.parent.mkdir(parents=True)
            heap.write_text('wrong heap')
            script=gate.replace('/parent-heaps',str(root/'heaps'))
            r=subprocess.run(['sh','-s'],input=script,text=True,capture_output=True)
            self.assertNotEqual(r.returncode,0)
            self.assertIn('Parent heap mismatch',r.stderr)
            (out/'work/native.py').write_text('drift')
            with self.assertRaises(ValueError):
                verify(out,'cisc')

    def test_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)/'test'
            stage('refine',out,fixture=True)
            verify(out,'refine',True)
            with self.assertRaises(ValueError):
                verify(out,'refine')
