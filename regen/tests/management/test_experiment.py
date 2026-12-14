"""Experiment acceptance. No provider requests. See docs/module-plans/05-experiments.md."""
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from regen.analysis.proof_structure import measure
from regen.management.budget import Budget
from regen.management.campaign import Campaign
from regen.management.reporting import contributions, export, status
from regen.management.snapshots import freeze
from regen.management.storage import compact, compress, read_check, reclaim
from regen.management.telemetry import SCHEMA, record
from regen.management.workers import UsageStream
from regen.tests.construction.test_theory_construction import (
    _ControlledMockWorker, _MockProofEvaluator, _mock_checker_factory)
from regen.tests.management.fixtures import bundle, call, prove


class Experiments(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='experiment-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.plan = bundle(self.root, {'A':['a','b']})
        self.run_dir = self.root/'run'
        ev = _MockProofEvaluator()
        self.factory = _mock_checker_factory(ev)
        override = patch('regen.checker.batch_checker.BatchWorker', lambda *a: _ControlledMockWorker(*a, ev))
        override.start()
        self.addCleanup(override.stop)

    def campaign(self, **opts):
        return Campaign(self.run_dir, self.plan, self.factory, **opts)

    def test_A01_three_windows_no_budget_reset(self):
        for n in range(3):
            with self.campaign(resume=bool(n), limits={'segment_wall_seconds': 1,'tokens':100}) as c:
                cmd = [sys.executable,'-c','import time; time.sleep(1.2); print(\'{"type":"turn.completed","usage":{"input_tokens":7}}\')']
                with patch('regen.management.workers.isolated_command', return_value=cmd):
                    result = c.run(cmd, timeout=9)
                self.assertEqual(result['pause_reason'], 'segment_elapsed')
                self.assertEqual(c.budget.tokens(), (n+1)*7)
                self.assertFalse(c.budget.pending())
        self.assertEqual(len(status(self.run_dir)['segments']), 3)
        self.assertEqual(len(list(self.run_dir.glob('snapshots/*/manifest.json'))), 3)

    def test_A02_A10_cutoff_excludes_late_green_and_draft(self):
        with self.campaign() as c:
            a = c.dispatch()
            call(a,'add_helper', helper_id='draft', statement='lemma abandoned: "True"',
                 intended_consumers=['a'],base_sha256=a.workspace.current_draft_sha256())
            prove(a,'a')
            time.sleep(.01)
            cutoff = c.budget.stamp()[2]
            prove(a,'b')
            snap = freeze(c,cutoff,'test')
            m = json.loads((snap/'manifest.json').read_text())
            self.assertTrue(m['specs']['a']['accepted'])
            self.assertFalse(m['specs']['b']['accepted'])
            src = next(snap.glob('*.thy')).read_text()
            self.assertIn('lemma a:',src)
            for invalid in ['oops','sorry','abandoned','lemma b:']:
                self.assertNotIn(invalid,src)
            call(a,'yield_theory')
            c.finish(a)
        from contextlib import redirect_stdout
        from regen.management.reporting import main
        for view in ('theories','checkers','storage','library'):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(['status',str(self.run_dir),'--'+view]),0)
            json.loads(output.getvalue())
        export(self.run_dir,self.root/'first')
        export(self.run_dir,self.root/'second')
        for path in (self.root/'first').iterdir():
            self.assertEqual(path.read_bytes(),(self.root/'second'/path.name).read_bytes())

    def test_A03_atomic_turn_receipts(self):
        b = Budget(self.root, {})
        self.addCleanup(b.close)
        b.begin('r','A')
        s = UsageStream(b,'r')
        s.drain(io.BytesIO(b'{"type":"turn.completed","usage":{"input_tokens":7,"cached_input_tokens":5}}\n'
                           b'{"type":"turn.completed","usage":{"output_tokens":4,"reasoning_output_tokens":2}}\n'),eof=True)
        self.assertEqual(b.tokens(),11)
        self.assertEqual(tuple(b.db.execute('SELECT count(*),sum(input_tokens),sum(output_tokens),'
                          'sum(cached_input_tokens),sum(reasoning_tokens) FROM turn_receipts').fetchone()),(2,7,4,5,2))
        b.finish('r',s.usage)
        self.assertEqual(b.tokens(),11)

    def test_A04_exclusion_does_not_refund(self):
        from regen.management.reporting import adjudicate
        original = [dict(id=1, ended_ms=100, disposition='charged')]
        decision = {'1':dict(disposition='excluded_infra_failure',reason='failed mount',evidence_ref='log1')}
        self.assertEqual(adjudicate(original,decision,set())[0]['disposition'],'excluded_infra_failure')
        self.assertEqual(original[0]['disposition'],'charged')
        with self.assertRaises(ValueError):
            adjudicate(original,decision,{1})
        with self.assertRaises(ValueError):
            adjudicate(original,{'1':dict(decision['1'],reason='')},set())

    def test_A05_A07_reclaim_only_old_private_heaps(self):
        with self.campaign() as c:
            ws = c.workspaces['A']
            ws.checker.shared_heaps = self.root/'base'
            ws.checker.shared_heaps.mkdir()
            base = ws.checker.shared_heaps/'HOL'
            base.write_bytes(b'base')
            for rev in (1,2):
                folder = ws.root/'contexts'/str(rev)/'heaps'
                folder.mkdir(parents=True)
                (folder/'Generated_Refine').write_bytes(b'user')
            ws.heaps_dir = folder
            with patch.object(ws.journal,'replay', return_value={'context_revision':2}):
                reclaim(c,ws,1)
                reclaim(c,ws,2)
            self.assertEqual(base.read_bytes(),b'base')
            self.assertFalse(list((ws.root/'contexts/1/heaps').iterdir()))
            self.assertEqual((folder/'Generated_Refine').read_bytes(),b'user')

    def test_A07_cold_cache_restore_and_failure(self):
        from regen.management.storage import evict_cold, restore_context
        with self.campaign() as c:
            a = c.dispatch()
            ws = a.workspace
            call(a,'yield_theory')
            c.finish(a)
            ws.checker.shared_heaps = self.root/'base'
            ws.heaps_dir = ws.checker.heaps_dir = ws.root/'contexts/1/heaps'
            ws.heaps_dir.mkdir(parents=True)
            (ws.heaps_dir.parent/'generated').mkdir()
            (ws.heaps_dir/'Generated_Refine').write_bytes(b'cache')
            marker = ws.heaps_dir.parent/'evicted.json'
            with patch.object(ws.journal,'replay',return_value=dict(context_revision=1, context_provider_bindings=[])):
                evict_cold(c)
                self.assertTrue(marker.exists())
                self.assertFalse(list(ws.heaps_dir.iterdir()))
                with patch.object(ws.checker,'build_generated_session',return_value={'verdict':'red'}):
                    with self.assertRaises(RuntimeError):
                        restore_context(c,ws)
                self.assertTrue(marker.exists())
                with patch.object(ws.checker,'build_generated_session',return_value={'verdict':'green'}) as build:
                    restore_context(c,ws)
                    build.assert_called_once()
                    self.assertFalse(marker.exists())

    def test_A08_archive_red_observation(self):
        with self.campaign() as c:
            a = c.dispatch()
            ws = a.workspace
            root = c.pool.executor.root
            path = root/'red/checks/000001/check.json'
            path.parent.mkdir(parents=True)
            payload = dict(independent_entries=dict(entry_id='a',requested_source_sha256='abc'),
                           check=dict(native_proof_state_full=dict(goals=['True'],local_assumptions=[])))
            path.write_text(json.dumps(payload))
            compact(root,'red')
            self.assertFalse(path.exists())
            self.assertEqual(read_check(root,path),payload)
            ref = dict(task_id='red',entry_id='a',segment=1,source_sha256='abc',context_revision=0)
            result = call(a,'lib_query',entry_id='a',observation_ref=ref)
            self.assertNotEqual(result['query_source'],'entry_declaration')
            with self.assertRaises(AssertionError):
                call(a,'lib_query',entry_id='a',observation_ref=dict(ref,source_sha256='wrong'))
            c.finish(a)

    def test_A09_lossless_zstd(self):
        p = self.root/'events.jsonl'
        raw = b'{"type":"turn.completed"}\n'*1000
        p.write_bytes(raw)
        compress(p)
        self.assertFalse(p.exists())
        self.assertEqual(subprocess.check_output(['zstd','-dcq',str(p)+'.zst']),raw)

    def test_A11_pause_on_low_disk(self):
        with self.campaign(limits={'disk_floor_gib':15}) as c:
            with patch('shutil.disk_usage') as usage:
                usage.return_value.free = 10 * 2**30
                result = c.run(['never-start'])
            self.assertEqual(result['pause_reason'],'disk_floor')
            self.assertFalse(c.budget.pending())
        with self.campaign(limits={'disk_floor_gib':15},resume=True) as c:
            self.assertFalse(c.pausing)

    def test_A12_queries_and_structured_yield(self):
        with self.campaign() as c:
            a = c.dispatch()
            call(a,'lib_query',entry_id='a',candidate_statement='True')
            call(a,'lib_new_since')
            call(a,'yield_theory',waiting_for_theories=['B'],wait_mode='any')
            c.finish(a)
        with closing(sqlite3.connect(self.run_dir/'telemetry.sqlite')) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM retrieval_queries').fetchone()[0],2)
            self.assertEqual(db.execute('SELECT count(*) FROM query_texts').fetchone()[0],1)
            self.assertIn('waiting_for_theories',str(db.execute('SELECT payload FROM events').fetchall()))
            self.assertEqual(db.execute('SELECT dropped_telemetry_events FROM health').fetchone()[0],0)

    def test_A13_unreachable_helpers_and_comments(self):
        self.assertEqual(contributions({'s'},{'a','b','x','y'},{('a','b'),('b','s'),('x','y')}),
                         dict(a=(1,1), b=(1,1), x=(1,0), y=(0,0)))
        self.assertEqual(measure('(* have\n (* wp *) *)\nhave "wp" by wp\n\\<comment> ‹wp›\nhence "True" by simp'),
                         dict(loc=2,have=1,hence=1,wp=1))

    def test_A14_volume(self):
        path = self.root/'volume.sqlite'
        with closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA)
            with db:
                for i in range(25000):
                    hits = [(f'artifact:{i+j:032x}','adapt_locally_only') for j in range(8)]
                    record(db,(1,1000,i,'tool','A','x'*32,None,
                               dict(action='lib_query',_retrieval=(None,'a',None,1,None,1,8,hits))))
            self.assertEqual(db.execute('SELECT count(*) FROM retrieval_hits').fetchone()[0],200000)
        print('A14 query fixture bytes',path.stat().st_size)
        self.assertLess(path.stat().st_size,100*2**20)

    def test_A15_changed_runtime_rejected(self):
        with self.campaign():
            pass
        with patch('regen.management.campaign.code_fingerprint',return_value={'git_head':'changed'}):
            with self.assertRaisesRegex(ValueError,'identity changed'):
                self.campaign(resume=True)
        with self.campaign(resume=True):
            pass
