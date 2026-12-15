"""Opt-in offline replay. Only the isolated copy gets new native tasks."""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from regen.checker.batch_checker import BatchWorker
from regen.management.__main__ import checker_factory, load_context
from regen.management.campaign import Campaign
from regen.tests.management.fixtures import call


@unittest.skipUnless(os.getenv('PM_SCHEDULING_FIXTURE'), 'needs original Scheduling snapshot')
class Replay(unittest.TestCase):
    def test_D9_real_prefix_watchdog_and_handoff(self):
        root = Path(os.environ['PM_SCHEDULING_FIXTURE']).resolve()
        args = json.loads((root / 'experiment.json').read_text())['args']
        ctx = load_context(Path(args[args.index('--dataset') + 1]))
        task = root / 'run/pool/executor/Scheduling-chk-8e9b04a69ddd'
        info = json.loads((task / 'task.json').read_text())
        src = root / 'run/theories/Scheduling'
        with tempfile.TemporaryDirectory(prefix='pm-scheduling-') as scratch:
            dest = Path(scratch) / 'theories/Scheduling'
            shutil.copytree(src / 'acceptance', dest / 'acceptance')
            shutil.copytree(task / 'document-snapshot', dest / 'document')
            shutil.copy(src / 'spec_manifest.json', dest)
            # Replaying the signed journal requires its original run identity.
            with patch('regen.management.campaign.uuid4', return_value=UUID(info['binding']['run_id'])):
                campaign = Campaign(scratch, root / 'plan/bundle', checker_factory(ctx),
                                    workers=1, slots=2, memory_mb=8192)
            with campaign as c:
                h = c.dispatch('Scheduling')
                ws = h.workspace
                before = ws.journal.replay()['accepted_order']
                self.assertEqual(len(before), 33)
                # Keep the ML budget intact. A short ML timeout can produce a valid
                # RED response, which does not exercise host watchdog recovery.
                transaction = BatchWorker.transaction

                def short_response(worker, action, *args, **kwargs):
                    if action == 'check':
                        kwargs['timeout'] = 15
                    return transaction(worker, action, *args, **kwargs)

                self.enterContext(patch.object(BatchWorker, 'transaction', short_response))
                tid = call(h, 'submit_check', entry_ids=info['request']['selected_ids'])['task_id']
                result = call(h, 'wait_check', task_id=tid, timeout=1)
                self.assertEqual(result['task_status'], 'still_running')
                self.assertEqual(call(h, 'yield_theory', summary='offline')['status'], 'draining')
                c.finish(h)
                other = c.dispatch('Address_Spaces')
                call(other, 'yield_theory')
                c.finish(other)
                c.jobs[('drain', 'Scheduling')].result(timeout=1200)
                row = c.pool.executor.get(tid)
                self.assertEqual(row['status'], 'completed', row.get('diagnostic'))
                first, second = row['result']['entry_results']
                self.assertEqual(first['status'], 'retryable_native_timeout')
                self.assertEqual(second['verdict'], 'not_checked')
                self.assertEqual(ws.journal.replay()['accepted_order'], before)
                self.assertEqual(ws.meta['schedule_state'], 'suspended')
                self.assertFalse(c.stopping.is_set())
                self.assertFalse(ws.pending_native_checks_count())
                again = c.dispatch('Scheduling')
                receipts = call(again, 'summary')['drained_checks']
                self.assertEqual(receipts[0]['task_id'], tid)
                self.assertEqual([x[1] for x in receipts[0]['unresolved']],
                                 ['retryable_native_timeout', 'not_reached'])
                call(again, 'yield_theory')
                c.finish(again)
