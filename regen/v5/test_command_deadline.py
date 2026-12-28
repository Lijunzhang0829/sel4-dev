"""Formal command timeout accounting and subset safety. Only the CLI prover is stubbed."""
import json
import os
import unittest
from unittest.mock import patch

from . import test_workflow as fixture
from .work import native


class Deadlines(unittest.TestCase):
    setUp = fixture.Workflow.setUp
    pm = fixture.Workflow.pm

    def test_budget(self):
        with patch.dict(os.environ, PM_AGENT="main", PM_COMMAND_TIMEOUT="25"):
            self.assertEqual(native.command_budget("check", 100), 25)
            self.assertEqual(native.command_budget("check-batch", 20), 20)
            self.assertEqual(native.command_budget("check-batch", 0), 25)
            self.assertEqual(native.command_budget("build", 0), 0)
            self.assertEqual(native.command_budget("checkpoint", 4000), 0)
            os.environ['PM_AGENT']='reconstruction'
            self.assertEqual(native.command_budget("check-batch", 9000), 0)
            os.environ['PM_AGENT']='main'
            os.environ['PM_COMMAND_TIMEOUT']='0'
            self.assertEqual(native.command_budget("check", 300), 0)
            os.environ['PM_COMMAND_TIMEOUT']='-1'
            with self.assertRaises(ValueError):
                native.command_budget("check", 300)

    def test_unrelated_timeout_is_not_evidence(self):
        marker=b"PM_COMMAND_TIMEOUT abc Goal_c0001 by 55 8.1\n"
        self.assertIsNone(native.command_timeout(marker, 'abcd', ['c0001']))
        self.assertIsNone(native.command_timeout(marker, 'abc', ['c0002']))
        self.assertIsNone(native.command_timeout(marker[:-5], 'abc', ['c0001']))

    def run_stub(self, tail, *args):
        src=self.work/'test.json'
        src.write_text(json.dumps({k:fixture.candidate() for k in ['c0001','c0002']}))
        script=self.base/'isabelle'
        script.write_text('#!/bin/sh\n'
            'echo \'Loading theory "Refine_Proofs.Goal_c0001"\'\n'
            'echo "PM_COMMAND_TIMEOUT $PM_NATIVE_RUN Goal_c0002 by 7 3.15"\n'
            'echo "*** timeout"\n'+tail+'\n')
        run=self.pm('check-batch',src,'--partial',*args,fail=True).split()[0]
        return json.loads((self.home/'runs'/run/'result.json').read_bytes())

    def test_partial_receipt_and_command_telemetry(self):
        row=self.run_stub('echo Goal_c0001 > "../verified-$PM_NATIVE_RUN"')
        self.assertEqual((row['status'],row['timeout_stage']),('partial','command'))
        self.assertEqual(row['verified'],['c0001'])
        self.assertEqual(row['command_timeouts'],[dict(target='c0002',theory='Goal_c0002',
                                                     command='by',line=7,seconds=3.15)])
        events=[json.loads(line) for line in (self.work/'state/timeline.jsonl').read_text().splitlines()]
        end=next(e for e in events if e['event_type']=='native_finished')
        self.assertEqual(end['command_timeouts'],row['command_timeouts'])
        self.pm('accept',row['run'],'--partial')
        self.assertEqual(list(json.loads((self.home/'selected.json').read_bytes())),['c0001'])

    def test_outer_timeout_preserves_command_error(self):
        row=self.run_stub('exec sleep 30','--timeout','1')
        self.assertEqual((row['status'],row['timeout_stage']),('timeout','wall'))
        self.assertEqual(row['command_timeouts'][0]['target'],'c0002')
        self.pm('accept',row['run'],'--partial',fail=True)

    def test_cannot_certify_timed_out_target_or_library(self):
        lib=dict(aux='lemma bad_lib: "True" by simp',imports=[],arch=False)
        item=dict(fixture.candidate(),libraries=[lib])
        (self.work/'verified-demo').write_text('Goal_c0001\n')
        row=dict(operation='check-batch',run='demo',allow_partial=True,returncode=0,
                 targets=['c0001','c0002'],loaded=['c0001'])
        for name in ('Goal_c0001',native.library_name(lib)):
            row['command_timeouts']=[dict(theory=name)]
            with self.assertRaisesRegex(ValueError,'timed-out proof'):
                native.verified_subset(self.work,row,{'c0001':item})
