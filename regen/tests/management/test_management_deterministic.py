"""Control-plane acceptance: use real journals, socket endpoints, subprocesses and WAL."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from contextlib import closing
import multiprocessing
import os
import subprocess
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from regen.construction.agent_harness import start_theory_service
from regen.management.budget import Budget, utilization
from regen.management.campaign import Campaign
from regen.management.lifecycle_tx import retirement_checks
from regen.tests.construction.test_theory_construction import (
    _ControlledMockWorker, _MockProofEvaluator, _mock_checker_factory,
)
from regen.tests.library.test_proof_library_and_harness import _run_agent_tool
from regen.tests.management.fixtures import bundle, prove, call


def interrupt_batch(root, plan, ready):
    evaluator = _MockProofEvaluator()
    evaluator.gates['second'] = (ready, threading.Event())
    with Campaign(root, plan, _mock_checker_factory(evaluator)) as campaign:
        with patch('regen.checker.batch_checker.BatchWorker',
                   lambda *args: _ControlledMockWorker(*args, evaluator)):
            agent = campaign.dispatch()
            for key in ('first', 'second'):
                call(agent, 'edit_proof', entry_id=key, proof_body='by simp',
                     base_sha256=agent.workspace.current_draft_sha256())
            task = call(agent, 'submit_check', entry_ids=['first', 'second'])
            agent.session.wait_check(task['task_id'])


class ManagementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='pmd-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run_dir = self.root / 'run'
        self.evaluator = _MockProofEvaluator()
        self.factory = _mock_checker_factory(self.evaluator)
        self.plan = bundle(self.root, {'A': ['a'], 'B': ['b'], 'C': ['c'], 'D': ['d']})
        mock_worker = patch('regen.checker.batch_checker.BatchWorker',
                            lambda *args: _ControlledMockWorker(*args, self.evaluator))
        declarations = patch('regen.checker.isabelle_node_checker.IsabelleChecker.check_declarations',
                             autospec=True, return_value={'verdict': 'green'})
        self.declarations = declarations.start()
        self.addCleanup(declarations.stop)
        mock_worker.start()
        self.addCleanup(mock_worker.stop)

    def campaign(self, **options):
        return Campaign(self.run_dir, self.plan, self.factory, **options)


    def _long_check(self, campaign):
        h = campaign.dispatch('A')
        call(h, 'edit_proof', entry_id='a', proof_body='by simp',
             base_sha256=h.workspace.current_draft_sha256())
        entered, release = threading.Event(), threading.Event()
        self.evaluator.gates['a'] = (entered, release)
        self.addCleanup(release.set)
        task = call(h, 'submit_check', entry_ids=['a'])['task_id']
        self.assertTrue(entered.wait(3))
        return h, task, release

    def test_D1_D3_poll_is_not_a_terminal_receipt(self):
        with self.campaign() as c:
            h, task, release = self._long_check(c)
            args = dict(task_id=task, timeout=.01, request_id='repeat')
            try:
                res = call(h, 'wait_check', **args)
                self.assertEqual(res['task_status'], 'still_running')
                self.assertTrue(res['stage'])
                self.assertEqual(h.workspace.pending_native_checks_count(), 1)
            finally:
                release.set()
            c.pool.executor.wait([task], timeout=5)
            self.assertEqual(call(h, 'wait_check', **args)['new_green'], ['a'])
            self.assertEqual(h.workspace.pending_native_checks_count(), 0)
            call(h, 'yield_theory')
            c.finish(h)

    def test_D4_synchronous_yield_failure_restores_lease(self):
        with self.campaign() as c:
            h = c.dispatch()
            with patch.object(h.workspace, 'drain', side_effect=TimeoutError):
                with self.assertRaises(TimeoutError):
                    h.session.yield_theory('failed')
            self.assertIsNone(h.workspace._closing_epoch)
            call(h, 'summary')
            c.finish(h)

    def test_D5_D6_background_drain_releases_worker_and_fences_edits(self):
        with self.campaign(workers=1, slots=2) as c:
            h, task, release = self._long_check(c)
            try:
                self.assertEqual(call(h, 'yield_theory', summary='waiting')['status'], 'draining')
                c.finish(h)
                self.assertFalse(c.scheduler.running)
                self.assertFalse(h.handle({'action':'summary'})['ok'])
                with self.assertRaises(RuntimeError):
                    c.dispatch('A')
                b = c.dispatch('B')
                prove(b, 'b')
                call(b, 'yield_theory')
                c.finish(b)
                # Cross a complete polling deadline with the first check still executing.
                self.assertFalse(c.jobs[('drain','A')].done())
                time.sleep(1.1)
                self.assertFalse(c.stopping.is_set())
            finally:
                release.set()
            c.jobs[('drain','A')].result(timeout=5)
            self.assertEqual(h.workspace.meta['checkpoint']['summary'], 'waiting')
            self.assertEqual(h.workspace.meta['checkpoint']['accepted_order'], ['a'])
            self.assertEqual(h.workspace.meta['schedule_state'], 'suspended')
            self.assertIsNone(h.workspace._closing_epoch)
            self.assertFalse(h.handle({'action':'summary'})['ok'])

    def test_D7_D10_pause_cancels_background_check_without_late_commit(self):
        with self.campaign(workers=1) as c:
            h, task, release = self._long_check(c)
            try:
                c.pause('segment_elapsed')
                with patch.object(c.pool.executor, 'cancel', wraps=c.pool.executor.cancel) as cancel:
                    c.finish(h)
                    deadline = time.monotonic() + 3
                    while not cancel.called and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertTrue(cancel.called)
                    release.set()
                    c.jobs[('drain','A')].result(timeout=6)
            finally:
                release.set()
            self.assertEqual(h.workspace.journal.replay()['accepted_order'], [])
            self.assertEqual(h.workspace.pending_native_checks_count(), 0)
            self.assertEqual(c.pool.executor.get(task)['status'], 'cancelled')

    def test_D6_failed_drain_fences_only_one_theory(self):
        with self.campaign(workers=1) as c:
            h, task, release = self._long_check(c)
            try:
                with patch.object(h.workspace, 'drain', side_effect=RuntimeError('lost checker')):
                    c.finish(h)
                    c.jobs[('drain', 'A')].result(timeout=5)
                self.assertIn('lost checker', c.scheduler.blocked['A'])
                self.assertFalse(c.stopping.is_set())
                b = c.dispatch('B')
                call(b, 'yield_theory')
                c.finish(b)
            finally:
                release.set()
            c.pool.executor.wait([task], timeout=5)
            self.assertFalse(h.workspace.journal.replay()['accepted_order'])
            self.assertEqual(h.workspace.meta['schedule_state'], 'blocked')

    def test_D8_discarded_worker_does_not_replay_prefix_for_next_entry(self):
        plan = bundle(self.root / 'multi', {'A': ['first', 'second']})
        with Campaign(self.run_dir, plan, self.factory) as c:
            h = c.dispatch()
            for key in ('first', 'second'):
                call(h, 'edit_proof', entry_id=key, proof_body='by simp',
                     base_sha256=h.workspace.current_draft_sha256())
            digest = 'f' * 64
            failure = dict(verdict='infrastructure_error', timeout_scope='candidate-watchdog',
                           timed_out=True, prefix_sha256=digest, returncode=124,
                           diagnostic='TIMEOUT', native_recovery=dict(
                               policy='discard-worker-rebuild-committed-prefix-v1',
                               retryable=True, worker_discarded=True, pending_discarded=True,
                               native_response_received=False, prefix_sha256=digest))
            with patch('regen.construction.independent_checks.check_document',
                       return_value={'check': failure}) as check:
                task = call(h, 'submit_check', entry_ids=['first', 'second'])
                result = call(h, 'wait_check', task_id=task['task_id'])
            check.assert_called_once()
            self.assertEqual([e['status'] for e in result['entry_results']],
                             ['retryable_native_timeout', 'not_reached'])
            self.assertEqual(result['new_green'], [])
            c.finish(h)

    def test_D6_campaign_loop_keeps_billing_other_workers_during_drain(self):
        # One physical Worker. A exits while its native task is in progress.
        # B must receive the same capacity before A's result is available.
        entered, release = threading.Event(), threading.Event()
        self.evaluator.gates['a'] = (entered, release)
        seen = []
        with self.campaign(workers=1, limits={'max_dispatches': 2}) as c:
            def runner(h, budget, *args, **kwargs):
                key = h.session.worker_id
                budget.ensure_begun(key, h.workspace.theory_id)
                seen.append(h.workspace.theory_id)
                if seen == ['A']:
                    call(h, 'edit_proof', entry_id='a', proof_body='by simp',
                         base_sha256=h.workspace.current_draft_sha256())
                    call(h, 'submit_check', entry_ids=['a'])
                    self.assertTrue(entered.wait(3))
                else:
                    self.assertEqual(c.workspaces['A'].meta['schedule_state'], 'draining')
                    release.set()
                    call(h, 'yield_theory')
                budget.finish(key, {'input_tokens': 9, 'output_tokens': 1})

            with patch('regen.management.campaign.run_worker', runner):
                try:
                    result = c.run(['offline'])
                finally:
                    release.set()
            self.assertEqual(result['status'], 'blocked')
            self.assertEqual(seen, ['A', 'B'])
            self.assertFalse(c.budget.pending())
            self.assertEqual(c.budget.tokens(), 20)
            self.assertFalse(c.stopping.is_set())
            self.assertEqual(c.workspaces['A'].meta['spec_status']['a'], 'green')
            self.assertEqual(c.workspaces['A'].meta['schedule_state'], 'suspended')

    def test_M3_concurrent_request_retry_and_bounded_cache(self):
        from regen.construction.workspace import ReservedByPendingCheckError
        with self.campaign() as c, ThreadPoolExecutor(2) as pool:
            a = c.dispatch()
            a._request_limit = 2
            params = dict(entry_id='a', proof_body='by simp', base_sha256=a.workspace.current_draft_sha256())
            gate = threading.Event()
            release = threading.Event()

            def slow(action, payload):
                if payload['request_id'] == 'pending':
                    gate.set()
                    self.assertTrue(release.wait(5))
                return {'version': 1}

            with patch.object(a, '_dispatch', side_effect=slow) as handler:
                job = pool.submit(call, a, 'edit_proof', request_id='pending', **params)
                self.assertTrue(gate.wait(2))
                try:
                    for key in ('second', 'third'):
                        call(a, 'edit_proof', request_id=key, **params)
                    self.assertIn('pending', a._requests)
                    self.assertLessEqual(len(a._requests), 2)
                    duplicate = pool.submit(call, a, 'edit_proof', request_id='pending', **params)
                finally:
                    release.set()
                self.assertEqual(job.result(), duplicate.result())
                self.assertEqual(handler.call_count, 3)
            for failure in (TimeoutError('slow'), ReservedByPendingCheckError('busy')):
                key = type(failure).__name__
                with patch.object(a, '_dispatch', side_effect=[failure, {'ok': True}]) as handler:
                    with self.assertRaisesRegex(AssertionError, key):
                        call(a, 'edit_proof', request_id=key, **params)
                    for _ in range(2):
                        self.assertTrue(call(a, 'edit_proof', request_id=key, **params)['ok'])
                    self.assertEqual(handler.call_count, 2)
                    with self.assertRaisesRegex(AssertionError, 'Conflicting request_id'):
                        call(a, 'edit_proof', request_id=key, **dict(params, proof_body='by auto'))
                    self.assertLessEqual(len(a._requests), 2)

    def test_M4_import_commit_boundary_and_missing_context(self):
        from regen.checker._runtime_io import digest
        from regen.management.transactions import Journal
        from regen.management.imports import activate
        source = 'theory Generated_02 imports Main begin end'
        binding = dict(theory='B', checkpoint='Generated_02', direct=True, source_hash=digest(source),
                       seal_id='cert', commit_id='head')
        def build(checker, theories):
            (checker.generated_dir.parent / 'heaps').mkdir()
            return {'verdict': 'green'}
        with self.campaign() as c:
            a = c.dispatch()
            ws = a.workspace
            c.seals['B'] = {'seal_evidence': {'source_text': source}}
            def fail(point):
                if point == phase:
                    raise InterruptedError(point)
            c.journal.fault = fail
            before = ws.summary_view()
            with (patch.object(ws.checker, 'close_prefix') as close,
                  patch('regen.management.imports.closure', return_value=[binding]),
                  patch('regen.checker.isabelle_node_checker.IsabelleChecker.build_generated_session',
                        autospec=True, side_effect=build)):
                for phase in ('pre-commit', 'post-decision'):
                    with self.assertRaisesRegex(InterruptedError, phase):
                        c.request_import(consumer_workspace=ws, lease_epoch=a.session.lease_epoch,
                                         provider_theory='B', seal_id='cert', expected_context_revision=0)
                    self.assertEqual(ws.summary_view(), before)
                    close.assert_not_called()
                    self.assertFalse((ws.root / 'contexts/1').exists())
                    self.assertEqual(len(list((ws.root / 'contexts').iterdir())), int(phase == 'post-decision'))
            self.assertTrue(ws._recovery_required)
            self.assertFalse(a.handle({'action': 'summary'})['ok'])
            campaign_id = c.id
        recovered = Journal(self.run_dir, campaign_id)
        self.assertEqual(recovered.events[-1]['kind'], 'applied')
        state = ws.journal.replay()
        self.assertEqual(state['context_revision'], 1)
        activate(ws, state)
        for folder in ('heaps', 'generated'):
            path = ws.root / 'contexts/1' / folder
            path.rename(path.with_suffix('.missing'))
            with self.assertRaisesRegex(ValueError, 'Missing generated'):
                activate(ws, state)
            path.with_suffix('.missing').rename(path)

    def test_M5_permanent_failures_do_not_retry(self):
        with self.campaign(seal_retries=2) as c:
            for exc in (FileNotFoundError('missing'), PermissionError('denied')):
                a = c.dispatch()
                prove(a, a.workspace.theory_id.lower())
                with patch('regen.management.publication.seal_theory_with_isabelle', side_effect=exc) as build:
                    call(a, 'request_seal', source_sha256=a.workspace.current_draft_sha256())
                    c.finish(a)
                    self.assertEqual(c.jobs[a.workspace.theory_id].result()['status'], 'blocked')
                    build.assert_called_once()
            self.assertFalse(any(row['kind'] == 'seal_retryable' for row in c.journal.events))

    def test_M6_existing_target_preflight_and_reserved_names(self):
        catalog = self.root / 'upstream.sqlite'
        with closing(sqlite3.connect(catalog)) as db:
            db.execute('CREATE TABLE premises(owner_theory TEXT)')
            db.execute("INSERT INTO premises VALUES ('Upstream.Foreign_Name')")
            db.commit()
        with self.campaign(foundation=catalog) as c:
            a, b = c.dispatch(), c.dispatch()
            for name in ('mAIN', 'HOL', 'Pure', 'semantic_ROOT', 'FOREIGN_name', 'Planner_Preflight_ALL',
                         'generated_10', 'complete_foo', 'Batch_Check_ab', 'b'):
                with self.subTest(name=name), self.assertRaisesRegex(AssertionError, 'Reserved'):
                    call(a, 'propose_migrate_spec', spec_id='a', target_theory={'new_theory': name}, reason='split')
            self.declarations.assert_not_called()
            before = [h.workspace.summary_view() for h in (a, b)]
            self.declarations.return_value = dict(verdict='red', diagnostic='ambiguous constant')
            with self.assertRaisesRegex(AssertionError, 'ambiguous constant'):
                call(a, 'propose_migrate_spec', spec_id='a', target_theory='B')
            checker, index = self.declarations.call_args.args
            self.assertIs(checker, b.workspace.checker)
            self.assertEqual(index['document_order'], ['b', 'a'])
            self.assertEqual(before, [h.workspace.summary_view() for h in (a, b)])
            self.assertFalse(any(e['kind'] == 'decision' for e in c.journal.events))

    def test_M7_delayed_turn_after_yield_and_json_noise(self):
        self.plan = bundle(self.root, {'A': ['a']})
        with self.campaign(limits={'theory_tokens': 12}) as c:
            result = c.run(['python', '-c', """
import json, subprocess, time
print('ordinary client diagnostic', flush=True)
print(json.dumps(dict(type='turn.completed', usage=dict(input_tokens=5))), flush=True)
print(json.dumps(dict(type='turn.started')), flush=True)
subprocess.check_output(['python', '/tool.py', 'yield_theory'])
time.sleep(2.6)
print(json.dumps(dict(type='turn.completed', usage=dict(input_tokens=4, output_tokens=3))), end='', flush=True)
"""], timeout=15)
            self.assertEqual(result['reasons'], {'A': 'blocked_budget'})
            self.assertEqual(c.budget.tokens(), 12)
            self.assertFalse(c.budget.pending())
            self.assertEqual(c.workspaces['A'].meta['cost_ledger']['tokens'], 12)

    def test_M7_two_active_workers_reach_shared_limit(self):
        self.plan = bundle(self.root, {'A': ['a'], 'B': ['b']})
        with self.campaign(workers=2, limits={'tokens': 12}) as c:
            result = c.run(['python', '-c', """
import json, time
print(json.dumps(dict(type='turn.completed', usage=dict(input_tokens=6))), flush=True)
time.sleep(25)
print(json.dumps(dict(type='turn.completed', usage=dict(input_tokens=50))), flush=True)
"""], timeout=40)
            self.assertEqual(result['status'], 'partial')
            self.assertEqual(c.budget.tokens(), 12)
            self.assertEqual([c.budget.tokens(name) for name in ('A', 'B')], [6, 6])
            self.assertEqual(c.budget.pending(), [])
            self.assertFalse(c.scheduler.running)

    def test_M7_parallel_observations_and_crash_tail(self):
        with self.campaign(limits={'tokens': 12}) as c:
            for key in ('A', 'B'):
                c.budget.begin(key, key)
                c.budget.heartbeat(key, observed_usage={'input_tokens': 5, 'output_tokens': 1})
            self.assertEqual(c.budget.tokens(), 12)
            self.assertIsNone(c.dispatch())
            c.budget.finish('A', {'input_tokens': 5, 'output_tokens': 1})
            self.assertEqual(c.budget.tokens(), 12)
            with self.assertRaisesRegex(ValueError, 'below'):
                c.budget.close_tail('B', {'input_tokens': 3}, 'invalid total')
        budget = Budget(self.run_dir, {'tokens': 12})
        try:
            self.assertEqual(budget.tokens(), 12)
            budget.close_tail('B', {'input_tokens': 7, 'output_tokens': 1}, 'full receipt')
            self.assertEqual(budget.tokens(), 14)
            self.assertEqual(budget.usage()['input_tokens'], 12)
        finally:
            budget.close()

    def test_M7_corrupt_tail_preserves_observed_cost(self):
        self.plan = bundle(self.root, {'A': ['a']})
        with self.campaign(worker_close_grace=.3) as c:
            result = c.run(['python', '-c', """
import json, subprocess, time
print(json.dumps(dict(type='turn.completed', usage=dict(input_tokens=9))), flush=True)
subprocess.check_output(['python', '/tool.py', 'yield_theory'])
print('{"type":"turn.completed","usage":', end='', flush=True)
time.sleep(30)
"""], timeout=10)
            self.assertEqual(result['status'], 'partial')
            self.assertEqual(result['metrics']['model_api_tokens']['total_api_tokens'], 9)
            self.assertEqual(c.budget.pending()[0]['tokens'], 9)
            self.assertFalse(c.scheduler.running)

    def test_M1_dual_queue_fifo_eligibility_and_blocked_quiescence(self):
        with self.campaign() as c:
            a, b = c.dispatch(), c.dispatch()
            self.assertEqual([a.workspace.theory_id, b.workspace.theory_id], ['A', 'B'])
            with self.assertRaises(RuntimeError):
                c.dispatch('A')
            c.scheduler.blocked['D'] = 'missing import'
            call(a, 'yield_theory')
            c.finish(a)
            third = c.dispatch()
            self.assertEqual(third.workspace.theory_id, 'C')
            c.finish(third)
            resumed = c.dispatch()
            self.assertEqual(resumed.workspace.theory_id, 'A')
            c.finish(b)
            c.finish(resumed)
            for name in 'ABC':
                c.scheduler.blocked[name] = 'missing environment'
            result = c.run([])
            self.assertEqual(result['status'], 'blocked')
            self.assertEqual(result['reasons'], c.scheduler.blocked)

    def test_M2_task_ownership_fencing_and_sync_native_drain_gates(self):
        self.plan = bundle(self.root, {'A': ['a', 'a2'], 'B': ['b']})
        with self.campaign() as c, ThreadPoolExecutor(2) as pool:
            a, b = c.dispatch(), c.dispatch()
            prove(a, 'a')
            tid = next(iter(a.workspace._in_flight))
            bad = b.handle(dict(action='wait_check', params=dict(task_id=tid)))
            self.assertEqual(bad['error_type'], 'PermissionError')
            self.assertFalse(c.library.query_failures(theory_id='B'))
            gate, release = threading.Event(), threading.Event()

            def slow(*args, **kwargs):
                gate.set()
                release.wait(5)
                raise RuntimeError('native failure')

            with patch('regen.construction.workspace.run_conditional_sketch', slow):
                sketch = pool.submit(b.session.check_sketch, target_entry_id='b', helper_ids=[])
                self.assertTrue(gate.wait(2))
                self.assertEqual(b.workspace._active_sync_native_ops, 1)
                transfer = pool.submit(b.session.yield_theory, 'wait')
                self.assertFalse(transfer.done())
                release.set()
                with self.assertRaisesRegex(RuntimeError, 'native failure'):
                    sketch.result()
                transfer.result()
                self.assertEqual(b.workspace.pending_native_checks_count(), 0)
            gate.clear()
            release.clear()
            with patch.object(c.library, '_try_native_rerank', slow):
                query = pool.submit(call, a, 'lib_query', entry_id='a2', native_rerank=True)
                self.assertTrue(gate.wait(3))
                change = pool.submit(call, a, 'request_import', provider_theory='B',
                                     seal_id='unsealed', expected_context_revision=0)
                deadline = time.monotonic() + 2
                while a.workspace._closing_epoch is None and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertFalse(change.done())
                self.assertEqual(a.workspace._active_sync_native_ops, 1)
                release.set()
                with self.assertRaisesRegex(AssertionError, 'native failure'):
                    query.result()
                with self.assertRaises(AssertionError):
                    change.result()
            self.assertEqual(a.workspace._active_sync_native_ops, 0)

    def test_M3_yield_closing_gate_idempotent_requeue_and_strict_window_ack(self):
        with self.campaign() as c, ThreadPoolExecutor(2) as pool:
            a = c.dispatch()
            ws = a.workspace
            for i in range(25):
                c.library.register_generalization_candidate(theory_id='B', helper_id=f'h{i}',
                    helper_name=f'h{i}', statement=f'lemma h{i}: "True"')
            first = call(a, 'lib_new_since', page_size=10)
            window = first['window_id']
            self.assertEqual(first['total_in_window'], 25)
            for page, width in [(3, 10), (2, 15)]:
                with self.assertRaises(AssertionError):
                    call(a, 'lib_new_since', window_id=window, page=page, page_size=width, ack=True)
            self.assertEqual(ws.meta['library_cursor'], 0)
            for page in (2, 3):
                call(a, 'lib_new_since', window_id=window, page=page, page_size=10)
            for _ in range(2):
                call(a, 'lib_new_since', window_id=window, page=3, page_size=10, ack=True)
            self.assertEqual(ws.meta['library_cursor'], first['upper_seq'])
            call(a, 'edit_proof', entry_id='a', proof_body='by simp', base_sha256=ws.current_draft_sha256())
            call(a, 'submit_check', entry_ids=['a'])
            a.install_tool_script(self.root)
            srv, thread, sock = start_theory_service(a, self.root / 'api')
            lost = patch.object(c, 'on_yield', side_effect=RuntimeError('lost notification'))
            hook = lost.start()
            try:
                with ws.sync_native(a.session.lease_epoch):
                    future = pool.submit(_run_agent_tool, sock, self.root, 'yield_theory',
                                         '--payload', '{"library_cursor":999999}')
                    deadline = time.monotonic() + 3
                    while ws._closing_epoch is None and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertEqual(ws._closing_epoch, a.session.lease_epoch)
                    for action, params in [('edit_proof', dict(entry_id='a', proof_body='by simp',
                                               base_sha256=ws.current_draft_sha256())),
                                           ('submit_check', {}), ('check_sketch', dict(target_entry_id='a', helper_ids=[])),
                                           ('lib_query', dict(entry_id='a', native_rerank=True))]:
                        code, res = _run_agent_tool(sock, self.root, action, '--payload', json.dumps(params))
                        self.assertEqual(code, 1, res)
                        self.assertEqual(res['error_type'], 'ReservedByPendingCheckError')
                self.assertIn('lost notification', future.result()[1]['error'])
                hook.assert_called_once()
                self.assertEqual(ws.journal.replay()['accepted_order'], ['a'])
                self.assertEqual(ws.pending_native_checks_count(), 0)
            finally:
                lost.stop()
                srv.shutdown()
                srv.server_close()
                thread.join()
            checkpoint = ws.meta['checkpoint']
            self.assertEqual(checkpoint['library_cursor'], first['upper_seq'])
            self.assertFalse(a.handle(dict(action='lib_new_since', params={'window_id': window}))['ok'])
        with self.campaign(resume=True) as c:
            c.on_yield(workspace=c.workspaces['A'], checkpoint=checkpoint)
            rows = [r for r in c.journal.events if r.get('key') == checkpoint['checkpoint_id']]
            self.assertEqual(len(rows), 1)

    def test_M5_sealing_fences_and_retry_exhaustion(self):
        with self.campaign(seal_retries=0) as c:
            a = c.dispatch()
            prove(a, 'a')
            sha = a.workspace.current_draft_sha256()
            entered, release = threading.Event(), threading.Event()
            def timeout(*args, **kwargs):
                entered.set()
                release.wait(4)
                raise TimeoutError('simulated timeout')
            with patch('regen.management.publication.seal_theory_with_isabelle', timeout):
                try:
                    ack = call(a, 'request_seal', source_sha256=sha, request_id='seal')
                    self.assertTrue(entered.wait(3))
                    self.assertEqual(call(a, 'request_seal', source_sha256=sha, request_id='seal'), ack)
                    with self.assertRaisesRegex(AssertionError, 'Conflicting request_id'):
                        call(a, 'request_seal', source_sha256='changed', request_id='seal')
                    with self.assertRaisesRegex(AssertionError, 'StaleLeaseError'):
                        call(a, 'edit_proof', entry_id='a', proof_body='by simp', base_sha256=sha)
                    with self.assertRaisesRegex(AssertionError, 'StaleLeaseError'):
                        call(a, 'request_seal', source_sha256=sha)
                    c.finish(a)
                    self.assertFalse(c.scheduler.running)
                finally:
                    release.set()
                self.assertEqual(c.jobs['A'].result()['status'], 'blocked')
                self.assertEqual(a.workspace.meta['schedule_state'], 'blocked')
                self.assertNotIn('A', c.seals)

    def test_M6_migration_crash_matrix_controlled_creation_and_empty_retirement(self):
        for stage in ('pre-commit', 'post-decision', 'source-written'):
            self.run_dir = self.root / stage
            with self.campaign() as c:
                a = c.dispatch()
                c.library.register_generalization_candidate(theory_id='A', helper_id='test',
                    helper_name='test', statement='lemma test: "True"')
                b = c.dispatch()
                window = call(b, 'lib_new_since')
                def crash(point):
                    if point == stage:
                        raise InterruptedError(point)
                c.journal.fault = crash
                with self.assertRaises(InterruptedError):
                    c.propose_migrate_spec(source_workspace=a.workspace, lease_epoch=a.session.lease_epoch,
                                           spec_id='a', target_theory='B')
            with self.campaign(resume=True) as c:
                owners = [k for k,w in c.workspaces.items() if 'a' in w.meta['spec_status']]
                self.assertEqual(owners, ['A' if stage == 'pre-commit' else 'B'])
                if stage != 'pre-commit':
                    ws = c.workspaces['A']
                    self.assertEqual(ws.meta['schedule_state'], 'retired')
                    self.assertTrue(all(retirement_checks(c, ws).values()))
                    c.verify_retirement(ws)
                    self.assertEqual(c.library.count_new_relevant(c.workspaces['B'])['new_relevant_count'], 0)
                    b = c.dispatch('B')
                    with self.assertRaisesRegex(AssertionError, 'another lease'):
                        call(b, 'lib_new_since', window_id=window['window_id'])
                    self.assertFalse(call(b, 'lib_new_since')['cards'])
        self.run_dir = self.root / 'new'
        with self.campaign() as c:
            a = c.dispatch()
            with patch('regen.checker.isabelle_node_checker.IsabelleChecker.check_declarations',
                       return_value={'verdict': 'red'}):
                with self.assertRaises(AssertionError):
                    call(a, 'propose_migrate_spec', spec_id='a', target_theory={'new_theory': 'Extra'},
                         reason='distinct locale')
            self.assertNotIn('Extra', c.workspaces)
            self.assertFalse((self.run_dir / 'theories/Extra').exists())

    def test_M5_pending_library_replays_on_resume_and_blocks_on_persistent_failure(self):
        with self.campaign() as c:
            with patch.object(c.library, 'reconcile_from_journals',
                              side_effect=sqlite3.OperationalError('database is locked')) as replay:
                c.deliver_library(c.workspaces['A'], replay)
                c.scheduler.blocked.update({name: 'fixture' for name in c.workspaces})
                result = c.run(['unused'])
                self.assertEqual(result['status'], 'blocked')
                self.assertEqual(result['pending_library'], ['A'])
                self.assertEqual(replay.call_count, 2)
        with self.campaign(resume=True) as c:
            self.assertFalse(c.pending_library)
            self.assertEqual([e['theories'] for e in c.journal.events
                              if e['kind'] == 'library_replayed'], [['A']])

    def test_M6_six_retirement_checks_and_live_window(self):
        with self.campaign() as c:
            a, b = c.dispatch(), c.dispatch()
            ws = a.workspace
            c.library.register_generalization_candidate(theory_id='A', helper_id='test',
                helper_name='test', statement='lemma test: "True"')
            window = call(b, 'lib_new_since')
            self.assertTrue(window['cards'])
            aid = window['cards'][0]['artifact_id']
            call(b, 'lib_expand', artifact_id=aid)
            c.budget.begin('usage', 'A')
            c.budget.finish('usage', {'input_tokens': 3, 'output_tokens': 2})
            call(a, 'propose_migrate_spec', spec_id='a', target_theory='B')
            c.finish(a)
            self.assertFalse(call(b, 'lib_new_since', window_id=window['window_id'])['cards'])
            with self.assertRaisesRegex(AssertionError, 'Unknown Library artifact'):
                call(b, 'lib_expand', artifact_id=aid)
            with self.assertRaisesRegex(ValueError, 'retired'):
                c.library.register_generalization_candidate(theory_id='A', helper_id='late',
                    helper_name='late', statement='lemma late: "True"')
            self.assertEqual(json.loads((ws.root / 'retirement.json').read_text())['cost']['tokens'], 5)
            with closing(sqlite3.connect(c.library.runtime_db_path)) as db:
                self.assertFalse(db.execute('SELECT 1 FROM artifact_fts WHERE artifact_id=?', (aid,)).fetchone())
            ledger = ws.meta['consumption_ledger']
            for key, change in [
                ('empty', patch.dict(ws.meta, spec_status={'a': 'unstarted'})),
                ('no_proofs', patch.dict(ledger, helpers={'h': {}})),
                ('unpublished', patch.dict(c.seals, A={})),
                ('independent', patch.object(b.workspace, '_bound_provider_theories', ('A',))),
                ('idle', patch.object(ws, '_active_sync_native_ops', 1)),
                ('archived', patch.object(Path, 'is_file', return_value=False)),
            ]:
                with self.subTest(key=key), change:
                    self.assertFalse(retirement_checks(c, ws)[key])
                    with self.assertRaises(ValueError):
                        c.verify_retirement(ws)
            c.verify_retirement(ws)
        with self.campaign(resume=True) as c:
            c.verify_retirement(c.workspaces['A'])

    def test_M6_helper_migration_race_and_retirement_guard(self):
        self.plan = bundle(self.root, {'A': ['move', 'keep'], 'B': ['b']})
        with self.campaign() as c, ThreadPoolExecutor(2) as pool:
            a, b = c.dispatch(), c.dispatch()
            gate, release = threading.Event(), threading.Event()
            self.evaluator.gates['keep'] = (gate, release)
            call(a, 'edit_proof', entry_id='keep', proof_body='by simp', base_sha256=a.workspace.current_draft_sha256())
            call(a, 'submit_check', entry_ids=['keep'])
            self.assertTrue(gate.wait(3))
            change = pool.submit(call, a, 'propose_migrate_spec', spec_id='move', target_theory='B')
            deadline = time.monotonic() + 2
            while not a.workspace._migration_draining and time.monotonic() < deadline:
                time.sleep(.01)
            try:
                self.assertFalse(change.done())
                with self.assertRaisesRegex(AssertionError, 'ReservedByPendingCheck'):
                    call(a, 'add_helper', helper_id='H', statement='lemma h: "True"', intended_consumers=['move'],
                         base_sha256=a.workspace.current_draft_sha256())
            finally:
                release.set()
            change.result()
            self.assertEqual(a.workspace.journal.replay()['accepted_order'], ['keep'])
            self.assertIn('move', b.workspace.meta['spec_status'])
            call(b, 'add_helper', helper_id='H', statement='lemma h: "True"', intended_consumers=['move'],
                 base_sha256=b.workspace.current_draft_sha256())
            with self.assertRaisesRegex(AssertionError, 'in_progress'):
                call(b, 'propose_migrate_spec', spec_id='move', target_theory='A')

    def test_M7_budget_wal_thresholds_abnormal_exit_and_utilization_metrics(self):
        now = [0.]
        budget = Budget(self.root, {'theory_tokens': 20}, lambda: now[0])
        for key in ('x', 'retry'):
            budget.begin(key, 'A')
            now[0] += 2
            self.assertTrue(budget.finish(key, {'input_tokens': 10}))
            self.assertFalse(budget.finish(key, {'input_tokens': 10}))
        self.assertTrue(budget.blocked('A'))
        budget.begin('tail', 'B')
        budget.close()
        budget = Budget(self.root, {'theory_tokens': 20})
        self.assertTrue(budget.blocked('A'))
        self.assertEqual(len(budget.pending()), 1)
        budget.close_tail('tail', {'output_tokens': 3}, 'verified provider receipt')
        self.assertEqual(budget.tokens(), 23)
        budget.close()
        ratios = utilization(10, 2, 1, 15, [{'execution_seconds': 6, 'queue_seconds': 2}])
        self.assertAlmostEqual(ratios['worker_idle_ratio'], .25)
        self.assertAlmostEqual(ratios['checker_utilization'], .6)
        self.assertAlmostEqual(ratios['queue_ratio'], .25)

    def test_M7_two_processes_dispatch_and_cumulative_token_limits(self):
        self.plan = bundle(self.root, {'A': ['a'], 'B': ['b']})
        limits = dict(dispatch_tokens=10, theory_tokens=20, wall_seconds=60)
        command = ['python', '-c', """
import json, time
key = json.load(open('/input/summary.json'))['open_ids'][0]
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10}}), flush=True)
if key == 'a':
    time.sleep(20)
"""]
        with self.campaign(limits=limits) as c:
            result = c.run(command)
            self.assertEqual(result['status'], 'blocked')
            self.assertEqual(result['reasons'], {'A': 'blocked_budget', 'B': 'blocked_budget'})
            self.assertFalse(c.budget.pending() or c.scheduler.running)
            rows = c.budget.db.execute('SELECT * FROM operations').fetchall()
            self.assertEqual(len(rows), 4)
            self.assertEqual(len({r['pid'] for r in rows}), 4)
            self.assertTrue(all(w.meta['schedule_state'] == 'suspended' for w in c.workspaces.values()))
            self.assertEqual(c.report()['model_api_tokens']['total_api_tokens'], 40)
        with self.campaign(resume=True, limits=limits) as c:
            self.assertIsNone(c.dispatch())
            self.assertEqual(c.budget.tokens('A'), 20)

    def test_M7_stop_drains_native_queue_and_rejects_failed_submission(self):
        with self.campaign(slots=1) as c, ThreadPoolExecutor(2) as pool:
            a, b = c.dispatch(), c.dispatch()
            for h, key in ((a, 'a'), (b, 'b')):
                call(h, 'edit_proof', entry_id=key, proof_body='by simp', base_sha256=h.workspace.current_draft_sha256())
            with patch.object(c.pool.executor, 'submit', side_effect=RuntimeError('queue unavailable')):
                with self.assertRaisesRegex(AssertionError, 'queue unavailable'):
                    call(a, 'submit_check', entry_ids=['a'])
            self.assertEqual(a.workspace.pending_native_checks_count(), 0)
            gate, release = threading.Event(), threading.Event()
            self.evaluator.gates['a'] = (gate, release)
            call(a, 'submit_check', entry_ids=['a'])
            self.assertTrue(gate.wait(3))
            call(b, 'submit_check', entry_ids=['b'])
            self.assertGreater(b.workspace.pending_native_checks_count(), 0)
            c.stop()
            draining = [pool.submit(c.finish, h) for h in (b, a)]
            release.set()
            for future in draining:
                future.result(timeout=10)
            self.assertIsNone(c.dispatch())
            self.assertFalse(c.scheduler.running)
            self.assertFalse(any(h.workspace.pending_native_checks_count() for h in (a, b)))

    def test_M7_recover_close_tail_allows_resume(self):
        from regen.management.__main__ import main
        with self.campaign() as c:
            c.budget.begin('lost', 'A')
        with self.assertRaisesRegex(RuntimeError, 'Unclosed'):
            self.campaign(resume=True)
        args = ['recover-close-tail', str(self.run_dir), 'lost', '--usage', '{"input_tokens":7}',
                '--note', 'verified test transcript']
        self.assertEqual(main(args), 0)
        self.assertEqual(main(args), 0)
        with self.campaign(resume=True) as c:
            self.assertEqual(c.report()['model_api_tokens']['total_api_tokens'], 7)
            self.assertFalse(c.budget.pending())

    def test_M10_model_adapter_isolated_offline_client(self):
        from regen.management.model_worker import ModelWorker
        self.plan = bundle(self.root, {'A': ['a']})
        home = self.root / 'test-home'
        home.mkdir()
        (home / 'auth.json').write_text('{}')
        binary = self.root / 'offline-client'
        binary.write_text("""#!/usr/local/bin/python3
import json, subprocess, sys
assert 'Construct the Isabelle Theory' in sys.stdin.read()
assert 'offline-model' in sys.argv
def rpc(action):
    return json.loads(subprocess.check_output(['python3', '/tool.py', action]))['data']
assert rpc('summary')['theory_id'] == 'A'
subprocess.check_output(['python3', '/tool.py', 'read_entry', '--entry-id', 'a'])
rpc('yield_theory')
print(json.dumps(dict(type='turn.completed', usage=dict(input_tokens=4, cached_input_tokens=2, output_tokens=1))))
""")
        binary.chmod(0o755)
        image = subprocess.check_output(['docker', 'image', 'inspect', '--format', '{{.Id}}',
                                         'python:3.11-slim'], text=True).strip()
        command = ModelWorker('offline-model', {'codex_bin': str(binary), 'model_isolation': {'image': image}})
        with (patch.dict(os.environ, CODEX_HOME=str(home), REGEN_PERSIST_PRIVATE_AUTH='0'),
              self.campaign(limits={'theory_tokens': 5, 'dispatch_soft_tokens': 3}) as c):
            result = c.run(command, timeout=30)
            self.assertEqual(result['status'], 'blocked', result)
            self.assertEqual(result['reasons'], {'A': 'blocked_budget'})
            self.assertEqual(result['metrics']['model_api_tokens']['cached_input_tokens'], 2)
            self.assertEqual(result['metrics']['model_token_attribution']['single_spec_dispatch_tokens'], {'a': 5})
            warning = next(c.workspaces['A'].root.glob('calls/*/budget-warnings.json'))
            self.assertEqual(json.loads(warning.read_text()), ['dispatch_soft_tokens'])
            self.assertIsNotNone(c.workspaces['A'].meta['checkpoint'])
            self.assertFalse(c.budget.pending())

    def test_M8_published_artifact_digest_survives_event_hashing(self):
        from regen.management.transactions import Journal
        journal = Journal(self.root, 'campaign')
        journal.add('published', theory='A', checksum='certificate-hash')
        replayed = Journal(self.root, 'campaign')
        self.assertEqual(replayed.events[0]['checksum'], 'certificate-hash')
        path = next(journal.directory.glob('*.json'))
        path.write_text(path.read_text().replace('certificate-hash', 'forged-hash'))
        with self.assertRaisesRegex(ValueError, 'Damaged Management journal'):
            Journal(self.root, 'campaign')

    def test_M8_crash_mid_batch_same_campaign_resume_and_tamper_rejection(self):
        self.plan = bundle(self.root, {'Batch': ['first', 'second']})
        ctx = multiprocessing.get_context('spawn')
        ready = ctx.Event()
        proc = ctx.Process(target=interrupt_batch, args=(self.run_dir, self.plan, ready))
        proc.start()
        try:
            self.assertTrue(ready.wait(10))
        finally:
            proc.kill()
            proc.join()
        with self.campaign(resume=True) as c:
            h = c.dispatch()
            self.assertEqual(h.session.read_summary()['accepted_order'], ['first'])
            prove(h, 'second')
            self.assertEqual(h.session.read_summary()['accepted_order'], ['first', 'second'])
            c.budget.begin('open', 'Batch')
            c.budget.heartbeat('open', os.getpid())
            with self.assertRaises(RuntimeError):
                c.budget.close_tail('open', {}, 'PID is live')
        with self.assertRaisesRegex(RuntimeError, 'Unclosed'):
            self.campaign(resume=True)
        with patch('regen.management.campaign.code_fingerprint', return_value='changed'):
            with self.assertRaisesRegex(ValueError, 'identity'):
                self.campaign(resume=True)
        projection = self.plan / 'projections/Generated_01.json'
        projection.write_text(projection.read_text().replace('second', 'changed'))
        with self.assertRaisesRegex(ValueError, 'Projection'):
            self.campaign(resume=True)
