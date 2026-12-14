import json
import sqlite3
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import time
import threading
from regen.checker.batch_checker import BatchWorker
import unittest
from unittest.mock import patch

from regen.construction.agent_harness import start_theory_service
from regen.management import integration, publication
from regen.management.campaign import Campaign
from regen.tests.construction.test_theory_construction import (
    _live_semantic_base_checker_factory, LIVE_DATASET_ROOT,
)
from regen.tests.library.test_proof_library_and_harness import _run_agent_tool
from regen.tests.management.fixtures import bundle, prove, call, seal, import_from


@unittest.skipUnless((LIVE_DATASET_ROOT / 'checker-context.json').exists(), 'requires Semantic_Base')
class ManagementLive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='pml-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.factory = _live_semantic_base_checker_factory()

    def test_A06_A10_three_workers_two_slots_and_partial_audit(self):
        from regen.management.__main__ import checker_factory
        from regen.management.snapshots import audit
        from regen.preparation.checker_context import load_context
        from regen.checker.heap_integrity import manifest
        from regen.checker._runtime_io import digest
        ctx = load_context(LIVE_DATASET_ROOT)
        before = manifest(ctx['heaps'])
        identity = dict(context=ctx['checker_context_id'], heaps=digest(before))
        plan = bundle(self.root, {'A':['aa','a_pending'],'B':['bb','b_pending'],'C':['cc','c_pending']})
        root = self.root/'partial'
        with Campaign(root, plan, checker_factory(ctx), workers=3, slots=2, environment=identity) as c:
            agents = [c.dispatch() for _ in range(3)]
            gate = threading.Barrier(3)
            def run(h):
                key = h.workspace.package['contract_ids'][0]
                gate.wait(timeout=10)
                prove(h,key)
                call(h,'yield_theory')
                c.finish(h)
            with ThreadPoolExecutor(3) as pool:
                list(pool.map(run, agents))
            self.assertEqual(c.pool.resources.peak_active, 2)
            waits = [r['queue_seconds'] for r in c.pool.resources.metrics]
            self.assertGreater(max(waits), 0.1)
            time.sleep(.01)
            c.pause()
            result = c.run(['unused'])
            folder = Path(result['snapshot'])
        self.assertEqual(audit(root,folder,ctx)['positive'], ['aa','bb','cc'])
        self.assertEqual(before,manifest(ctx['heaps']))
        path = next(folder.glob('*.thy'))
        path.write_text(path.read_text()+' ')
        with self.assertRaisesRegex(ValueError,'Changed cutoff source'):
            audit(root,folder,ctx)

    def test_live_M0_M2_planning_bundle_single_vs_dual_slot_and_no_nested_deadlock(self):
        plan = bundle(self.root, {'A': ['a'], 'B': ['b']})
        index = plan / 'file-generation-list.json'
        saved = index.read_bytes()
        data = json.loads(saved)
        data['files'][0]['projection_sha256'] = 'wrong'
        index.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            Campaign(self.root / 'bad', plan, self.factory)
        index.write_bytes(saved)
        for slots in (1, 2):
            with Campaign(self.root / str(slots), plan, self.factory, slots=slots) as campaign:
                agents = [campaign.dispatch() for _ in range(2)]

                def work(h):
                    folder = h.workspace.root
                    h.install_tool_script(folder)
                    srv, thread, sock = start_theory_service(h, folder / 'api')
                    try:
                        def rpc(action, **params):
                            code, response = _run_agent_tool(sock, folder, action, '--payload', json.dumps(params))
                            self.assertEqual(code, 0, response)
                            return response['data']
                        summary = rpc('summary')
                        key = summary['open_ids'][0]
                        # A one-command proof may finish before the peer receives its
                        # request. Measure actual overlapping kernel work, not RPC latency.
                        proof = 'proof -\n' + ''.join(
                            f'  have step{i}: "True" by simp\n' for i in range(32)
                        ) + '  show True by simp\nqed'
                        rpc('edit_proof', entry_id=key, proof_body=proof, base_sha256=summary['source_sha256'])
                        task = rpc('submit_check', entry_ids=[key])
                        result = rpc('wait_check', task_id=task['task_id'])
                        self.assertEqual(result['new_green'], [key], result)
                    finally:
                        srv.shutdown()
                        srv.server_close()
                        thread.join()
                barrier = threading.Barrier(2)
                original = BatchWorker.transaction

                def synchronized(worker, action, *args, **kwargs):
                    if slots == 2 and action == 'check':
                        barrier.wait(timeout=90)
                    return original(worker, action, *args, **kwargs)

                with patch.object(BatchWorker, 'transaction', synchronized), ThreadPoolExecutor(2) as pool:
                    list(pool.map(work, agents))
                self.assertEqual(campaign.pool.resources.peak_active, slots)
                timings = []
                for h in agents:
                    task = next(iter(h.workspace._in_flight))
                    progress = campaign.pool.executor.get(task)['result']['entry_results'][0]['native_progress']
                    start, end = progress['candidate_start_us'], progress['candidate_end_us']
                    self.assertGreater(end, start)
                    timings.append((start, end))
                overlap = min(t[1] for t in timings) - max(t[0] for t in timings)
                self.assertEqual(overlap > 0, slots == 2, timings)
                if slots == 1:
                    seal(campaign, agents[0])
                for agent in agents:
                    if agent.workspace.meta['active_worker_id']:
                        agent.session.yield_theory('done')
                    campaign.finish(agent)

    def test_live_M4_nonempty_consumer_import_reverification_rollback_and_dedup(self):
        plan = bundle(self.root, {'A': ['a'], 'A2': ['a2'], 'B': ['b1', 'b2']})
        with Campaign(self.root / 'run', plan, self.factory) as campaign:
            for key in ('a', 'a2'):
                h = campaign.dispatch()
                prove(h, key)
                if key == 'a':
                    with patch.object(campaign.library, 'reconcile_from_journals',
                                      side_effect=sqlite3.OperationalError('database is locked')):
                        seal(campaign, h)
                    self.assertTrue(h.workspace.meta['sealed'])
                    self.assertIn('A', campaign.pending_library)
                    campaign.reconcile_library()
                    self.assertFalse(campaign.pending_library)
                else:
                    seal(campaign, h)
            h = campaign.dispatch()
            ws = h.workspace
            call(h, 'add_helper', helper_id='H', statement='lemma local_h: "True"',
                 intended_consumers=['b1'], proof_body='by simp', base_sha256=ws.current_draft_sha256())
            prove(h, 'b1', 'by (rule local_h)', ['H', 'b1'])
            call(h, 'edit_proof', entry_id='b2', proof_body='by (rule a)', base_sha256=ws.current_draft_sha256())
            before = ws.summary_view()
            with patch('regen.management.imports.reverify', side_effect=ValueError('injected recheck failure')):
                with self.assertRaisesRegex(AssertionError, 'injected'):
                    import_from(h, campaign, 'A')
            self.assertEqual(ws.summary_view(), before)
            self.assertFalse(list((ws.root / 'contexts').iterdir()))
            self.assertTrue(all(c in campaign.pool._checkers for c in campaign.pool.resources.residents.values()))
            revisions = dict(ws.meta['accepted_revisions'])
            with patch.object(campaign.library, 'index_import_revision',
                              side_effect=sqlite3.OperationalError('database is locked')):
                import_from(h, campaign, 'A')
            self.assertIn('B', campaign.pending_library)
            campaign.reconcile_library()
            self.assertTrue(all(ws.meta['accepted_revisions'][k] != v for k, v in revisions.items()))
            self.assertIn('by (rule a)', (ws.doc_dir / 'draft.thy').read_text())
            task = call(h, 'submit_check', entry_ids=['b2'])
            result = call(h, 'wait_check', task_id=task['task_id'])
            self.assertEqual(result['new_green'], ['b2'], result)
            import_from(h, campaign, 'A2')
            from regen.infrastructure.incremental_log import read_artifact
            for path in reversed(sorted((ws.journal.directory / 'commits').glob('*.json'))):
                row = read_artifact(path)
                if row['event'] == 'import_revision':
                    campaign.library.index_import_revision(dict(commit_id=row['commit_id'], sequence=row['sequence'],
                                                               acceptance_dir=str(ws.journal.directory)))
            campaign.library.reconcile_from_journals([ws])
            with closing(sqlite3.connect(campaign.library.runtime_db_path)) as db:
                stale = db.execute('SELECT count(*) FROM artifact_fts f LEFT JOIN live_artifacts a '
                                   'ON a.artifact_id=f.artifact_id WHERE a.artifact_id IS NULL').fetchone()[0]
                self.assertEqual(stale, 0)
                self.assertEqual(db.execute("SELECT count(*) FROM artifacts WHERE theory_id='B' "
                                            "AND entry_id='H'").fetchone()[0], 3)
            self.assertEqual(campaign.report()['reuse_and_consumption']['intra_theory_native_pairs'], 1)
            sealed = seal(campaign, h)
            self.assertEqual(sealed['accepted_revisions'], ws.meta['accepted_revisions'])

    def test_live_M5_diamond_transitive_seal_attribution_and_failure_routing(self):
        prop = '"(n::nat) * 7 + n * 11 = n * 18"'
        plan = bundle(self.root, {'A': ['a'], 'B1': ['b1'], 'B2': ['b2'], 'C': ['c']},
                      {'c': 'lemma c: ' + prop})
        with Campaign(self.root / 'run', plan, self.factory) as campaign:
            h = campaign.dispatch()
            self.assertFalse(h.handle({'action': 'request_seal', 'params': {
                'source_sha256': h.workspace.current_draft_sha256()}})['ok'])
            call(h, 'add_helper', helper_id='unused', statement='lemma h_unused: "True"',
                 intended_consumers=['a'], base_sha256=h.workspace.current_draft_sha256())
            call(h, 'add_helper', helper_id='root', statement='lemma h_root [simp]: ' + prop,
                 intended_consumers=['a'], proof_body='by presburger', base_sha256=h.workspace.current_draft_sha256())
            prove(h, 'a', entries=['root', 'a'])
            actual = publication.seal_theory_with_isabelle
            attempts = []
            def flaky(*args, **kwargs):
                if not attempts:
                    attempts.append(1)
                    raise TimeoutError('injected timeout')
                return actual(*args, **kwargs)
            with patch.object(publication, 'seal_theory_with_isabelle', flaky):
                sha = h.workspace.current_draft_sha256()
                call(h, 'request_seal', source_sha256=sha)
                for action, params in [('request_seal', dict(source_sha256=sha)),
                                       ('edit_proof', dict(entry_id='a', proof_body='by simp', base_sha256=sha))]:
                    rejection = h.handle(dict(action=action, params=params))
                    self.assertEqual(rejection.get('error_type'), 'StaleLeaseError', rejection)
                campaign.finish(h)
                a = campaign.jobs['A'].result(timeout=900)
            self.assertIn('h_unused', (h.workspace.doc_dir / 'draft.thy').read_text())
            self.assertEqual(sum(e['kind'] == 'seal_retryable' for e in campaign.journal.events), 1)
            self.assertEqual(sum(e['kind'] == 'published' for e in campaign.journal.events), 1)
            self.assertNotIn('h_unused', a['published_source'])
            for key in ('b1', 'b2'):
                h = campaign.dispatch()
                import_from(h, campaign, 'A')
                prove(h, key)
                seal(campaign, h)
            h = campaign.dispatch()
            for name in ('B1', 'B2'):
                import_from(h, campaign, name)
            self.assertEqual(len(h.workspace.checker.imports()), 2)
            self.assertEqual(len(h.workspace.checker.provider_closure), 3)
            card = next(c for c in call(h, 'lib_query', entry_id='c')['cards'] if c['source_theory'] == 'A' and c['name'] == 'h_root')
            self.assertEqual(card['usage_mode'], 'direct_imported_fact')
            self.assertFalse(card['bound_export']['direct'])
            prove(h, 'c', '(* b2 *) by simp')
            seal(campaign, h)
            self.assertEqual(campaign.report()['reuse_and_consumption']['cross_theory_native_pairs'], 1)
            self.assertIn('repository_seal', integration.verify(campaign))

    def test_live_M9_M10_cleanroom_repository_seal_and_worker_process_e2e(self):
        plan = bundle(self.root, {'A': ['a'], 'B': ['b'], 'Old': ['extra']})
        with Campaign(self.root / 'run', plan, self.factory, slots=2) as c:
            a = c.dispatch('A')
            prove(a, 'a')
            seal(c, a)
            b = c.dispatch('B')
            import_from(b, c, 'A')
            old = c.dispatch('Old')
            c.budget.begin('before-move', 'Old')
            c.budget.finish('before-move', {'output_tokens': 5})
            call(old, 'propose_migrate_spec', spec_id='extra', target_theory='B')
            c.finish(old)
            self.assertEqual(old.workspace.meta['schedule_state'], 'retired')
            self.assertEqual(json.loads((old.workspace.root / 'retirement.json').read_text())['cost']['tokens'], 5)
            self.assertEqual(b.workspace.meta['spec_status']['extra'], 'unstarted')
            call(b, 'propose_migrate_spec', spec_id='extra', target_theory={'new_theory': 'New'},
                 reason='separate locale')
            call(b, 'yield_theory')
            c.finish(b)
            command = ['python', '-c', """
import json, subprocess, os
def rpc(action, **params):
    result = subprocess.check_output(['python', '/tool.py', action, '--payload', json.dumps(params)])
    return json.loads(result)['data']
s = rpc('summary')
assert s['source_sha256'] == json.load(open('/input/summary.json'))['source_sha256']
assert os.getcwd() == '/workspace' and not os.path.exists('/theories')
key = s['open_ids'][0]
body = 'by (rule a)' if key == 'b' else 'by simp'
rpc('edit_proof', entry_id=key, proof_body=body, base_sha256=s['source_sha256'])
task = rpc('submit_check', entry_ids=[key])
assert rpc('wait_check', task_id=task['task_id'])['new_green'] == [key]
if key == 'b':
    import time
    assert rpc('request_seal', source_sha256=rpc('summary')['source_sha256'])['status'] == 'sealing'
    time.sleep(2.5)
print(json.dumps(dict(type='turn.completed', usage=dict(input_tokens=10, output_tokens=2))), flush=True)
"""]
            result = c.run(command)
            self.assertIn('repository_seal', result)
            self.assertEqual(result['ownership'], {'a': 'A', 'b': 'B', 'extra': 'New'})
            report = result['metrics']
            self.assertEqual(report['fixed_specs_completed'], report['fixed_specs_total'])
            self.assertEqual(report['total_proof_loc'], 3)
            self.assertEqual(report['reuse_and_consumption']['cross_theory_native_pairs'], 1)
            self.assertEqual(report['reuse_and_consumption']['distinct_native_helper_consumer_pairs'], 0)
            self.assertEqual(report['model_api_tokens']['total_api_tokens'], 29)
            self.assertFalse(c.budget.pending() or c.scheduler.running)
            with patch.dict(a.workspace.meta, sealed=False):
                with self.assertRaisesRegex(ValueError, 'Open Theory'):
                    integration.verify(c)
            path = a.workspace.checker.generated_dir / (c.seals['A']['checkpoint_theory'] + '.thy')
            data = path.read_bytes()
            path.write_bytes(b' ' + data)
            with self.assertRaisesRegex(ValueError, 'source changed'):
                integration.verify(c)
            path.write_bytes(data)
            record = old.workspace.root / 'retirement.json'
            data = record.read_bytes()
            record.write_text(json.dumps(dict(json.loads(data), draft='tampered')))
            with self.assertRaisesRegex(ValueError, 'Invalid retirement'):
                integration.verify(c)
            record.write_bytes(data)
