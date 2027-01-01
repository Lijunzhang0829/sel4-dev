from pathlib import Path
import json
import tempfile
import unittest
from .prepare import BASE, graph_order, render, sha


class Check(unittest.TestCase):
    def test_dependencies(self):
        self.assertEqual(graph_order({'b':['a'],'a':[]}),['a','b'])
        for dag in ({'b':['a']},{'b':['a'],'a':['b']}):
            with self.assertRaises(ValueError):
                graph_order(dag)

    def test_replacements(self):
        with tempfile.TemporaryDirectory() as tmp:
            d=Path(tmp)
            (d/BASE).mkdir(parents=True)
            f=d/BASE/'A.lean'
            s='theorem α : (let a := 1; a = 1) := by sorry /- x0001 -/\nprivate theorem b : True := by sorry /- x0002 -/\n'
            f.write_text(s)
            spec=dict(templates={f.name:sha(f.read_bytes())},
                      contracts=[dict(id='x0001',file=f.name),dict(id='x0002',file=f.name)])
            (d/'benchmark.json').write_text(json.dumps(spec))
            for batch in ({},{'x0001':'rfl'},{'x0001':'rfl','x0002':'','x3':'x'}):
                with self.assertRaises(ValueError):
                    render(d,batch,d/'bad')
            render(d,{'x0001':'rfl'},d/'partial',True)
            self.assertEqual((d/'partial'/BASE/f.name).read_text(),s.replace('by sorry /- x0001 -/','rfl'))
            render(d,{'x0001':':= rfl','x0002':'\n  trivial'},d/'full')
            self.assertNotIn('sorry',(d/'full'/BASE/f.name).read_text())
            f.write_text('changed')
            with self.assertRaises(ValueError):
                render(d,{},d/'bad',True)
