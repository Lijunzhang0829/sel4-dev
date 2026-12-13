import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from regen.__main__ import select_specs
from regen.checker._runtime_io import digest
from regen.management.budget import Budget
from regen.management.export import export_repository
from regen.management.pricing import sol_estimate, planner_receipts


class PipelineTests(unittest.TestCase):
    def test_exact_scope(self):
        rows = [{'name': name, 'contract_id': str(i)} for i, name in enumerate(('foo', 'bar', 'bar'))]
        source = dict(contracts=rows, planning_input_id='full')
        scope = select_specs(source, ['foo'])
        self.assertEqual(scope['contracts'], rows[:1])
        self.assertNotEqual(scope['planning_input_id'], 'full')
        for names in (['bar'], ['foo', 'foo'], ['missing']):
            with self.assertRaises(ValueError):
                select_specs(source, names)

    def test_estimate(self):
        usage = dict(input_tokens=140189, cached_input_tokens=116736, output_tokens=630)
        self.assertEqual(sol_estimate(usage)['estimated_usd'], 0.0648796)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'transcript').mkdir()
            (root / 'transcript/call.ndjson').write_text(json.dumps(dict(type='turn.completed', usage=usage)))
            self.assertEqual(planner_receipts(root, 'gpt-6.2-sol')['price'], sol_estimate(usage))

    def test_limit_survives_resume(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(2):
                b = Budget(Path(td), {'max_dispatches': 1})
                try:
                    if i == 0:
                        b.begin('x', 'A')
                        b.finish('x', {'input_tokens': 1})
                    with self.assertRaises(RuntimeError):
                        b.begin('y', 'B')
                    self.assertFalse(b.exhausted())
                finally:
                    b.close()

    def test_export(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest = root / 'export'
            build = dict(session='Generated_Refine', theories=['Generated_01'], verdict='green',
                         root_content='root', root_sha256=hashlib.sha256(b'root').hexdigest(),
                         source_files={'Generated_01': 'exact source'})
            seal = dict(build=build, theories={'X': 'id'})
            path = root / 'repository-seal.json'
            path.write_text(json.dumps(dict(seal, repository_seal=digest(seal))))
            export_repository(root, dest)
            self.assertEqual((dest / 'Generated_01.thy').read_bytes(), b'exact source')
            with self.assertRaises(FileExistsError):
                export_repository(root, dest)
            path.write_text(path.read_text().replace('exact', 'changed'))
            with self.assertRaises(ValueError):
                export_repository(root, root / 'bad')
