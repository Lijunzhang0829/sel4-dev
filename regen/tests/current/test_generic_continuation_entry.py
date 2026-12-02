import json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from regen.infrastructure.incremental_log import enable,write_artifact,read_artifact
from regen.infrastructure.experiment_ledger import Ledger
from regen.infrastructure.generic_continuation import prepare,prompt

class ContinuationTests(unittest.TestCase):
    def fixture(self,tmp):
        source=Path(tmp)/'old';source.mkdir();enable(source)
        dataset=Path(tmp)/'dataset';dataset.mkdir()
        config=dict(model='gpt-6-astra',effort='medium',threads=4,transport_idle_timeout=900,preflight_seconds=900,check_timeout=900,candidate_timeout=120,run_id='old')
        current={'epoch':4,'run':str(source/'proof-runs/0004'),'plan_id':'plan','allocation':{'T':['c']}}
        for name,value in [('launch.json',{'config':config,'dataset':str(dataset),'inactivity_seconds':7200}),('current-plan.json',current),('result.json',{'passed':False,'error':{'message':'invalid limit60'}}),('planning-draft.json',{'epoch':4}),('plans/0004/control/state.json',{'sequence':1})]:
            write_artifact(source/name,value,immutable=True)
        ledger=Ledger(source,'old',clock=lambda:10)
        ledger.append('experiment_started');ledger.append('plan_accepted',**current)
        ledger.append('usage_snapshot',thread_id='old-thread',total={'totalTokens':100},delta={'totalTokens':100},scope={})
        ledger.append('experiment_finished',passed=False)
        out=Path(tmp)/'new';out.mkdir();enable(out)
        return source,out,dataset,config,ledger
    def test_authorized_fork_preserves_event_chain_and_operational_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            source,out,dataset,config,old=self.fixture(tmp)
            def fork(a,b,*,checkpoint,run_id,include_proofmason):
                self.assertEqual(a,source/'proof-runs/0004')
                self.assertIsNone(checkpoint)
                self.assertNotEqual(run_id,b.name)
                self.assertFalse(include_proofmason)
                b.mkdir(parents=True)
            with patch('regen.execution.repository_execution.fork_workspace_continuation',side_effect=fork):
                ledger,binding=prepare(out,source,dataset,{**config,'run_id':'new'},7200)
            self.assertEqual(ledger.rows,old.rows);self.assertEqual(ledger.run_id,'old')
            self.assertEqual(read_artifact(out/'current-plan.json')['run'],str(out/'proof-runs/0004'))
            self.assertEqual(read_artifact(source/'current-plan.json')['run'],str(source/'proof-runs/0004'))
            self.assertEqual(read_artifact(out/'plans/0004/control/state.json'),{'sequence':1})
            self.assertFalse(binding['pending_tool_replayed']);self.assertFalse(binding['old_thread_restored'])
            self.assertIn('1..50',prompt(binding))
            ledger.append('experiment_resumed');self.assertEqual(len(Ledger(source,'old').rows),4)
    def test_continuation_of_continuation_validates_original_pointer_binding(self):
        from regen.execution import repository_execution as execution
        from regen.tests.current.test_continuation_providers import ContinuationProvidersTest

        proofs = ContinuationProvidersTest()
        proofs.setUp()
        self.addCleanup(proofs.doCleanups)

        def initialize(destination, context, run_id, schedule, **options):
            destination.parent.mkdir(parents=True, exist_ok=True)
            run = proofs.initialize(destination)
            run['run_id'] = run_id
            write_artifact(destination/'run.json', run)
            return run

        with tempfile.TemporaryDirectory() as tmp:
            source,out,dataset,config,old=self.fixture(tmp)
            # A legacy continuation stored just the epoch as its proof run ID.
            with patch.object(execution,'init_run',side_effect=initialize), patch.object(execution,'progress'):
                original = source/'proof-runs/0004'
                legacy = execution.fork_workspace_continuation(proofs.source, original)
                self.assertEqual(legacy['run_id'], '0004')
                identities = {legacy['run_id']}
                third = Path(tmp)/'another-parent'/out.name
                third.mkdir(parents=True)
                enable(third)
                for parent, target in ((source, out), (out, third)):
                    ledger,binding = prepare(target,parent,dataset,config,7200)
                    current = read_artifact(target/'current-plan.json')
                    run_dir = Path(current['run'])
                    self.assertEqual(run_dir, target/'proof-runs/0004')
                    run = read_artifact(run_dir/'run.json')
                    self.assertNotIn(run['run_id'], identities)
                    identities.add(run['run_id'])
                    state = execution.journal(run_dir, run, proofs.packages['Target']).replay()
                    self.assertEqual(state['proofs'], {'helper':'by simp'})
                    self.assertEqual(ledger.run_id, old.run_id)
                    self.assertEqual(ledger.rows, old.rows)
                    self.assertEqual(binding['source_root'], str(parent))
                    write_artifact(target/'launch.json',read_artifact(parent/'launch.json'))
                    write_artifact(target/'result.json',{'passed':False})

    def test_rollback_passes_checkpoint_and_new_workspace_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            source,out,dataset,config,history = self.fixture(tmp)
            history.append('plan_revision_started',epoch=5)
            history.append('experiment_finished',passed=False)
            original = source/'proof-runs/0004'
            checkpoint = {'source_run':str(original), 'theories':{}}
            with patch('regen.infrastructure.generic_continuation.rollback_checkpoint',return_value=checkpoint), \
                 patch('regen.execution.repository_execution.fork_workspace_continuation') as fork:
                prepare(out,source,dataset,config,7200,restore_before_revision=5)
            self.assertEqual(fork.call_args.args,(original,out/'proof-runs/0004'))
            self.assertIs(fork.call_args.kwargs['checkpoint'],checkpoint)
            self.assertTrue(fork.call_args.kwargs['run_id'])
            self.assertNotEqual(fork.call_args.kwargs['run_id'],'0004')

    def test_reject_changed_model_or_dataset_before_fork(self):
        with tempfile.TemporaryDirectory() as tmp:
            source,out,dataset,config,_=self.fixture(tmp)
            with patch('regen.execution.repository_execution.fork_workspace_continuation') as fork:
                with self.assertRaisesRegex(ValueError,'model'):prepare(out,source,dataset,{**config,'model':'other'},7200)
                with self.assertRaisesRegex(ValueError,'dataset'):prepare(out,source,Path(tmp)/'different',config,7200)
                fork.assert_not_called()
    def test_current_plan_tamper_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            source,out,dataset,config,_=self.fixture(tmp)
            current=read_artifact(source/'current-plan.json');current['allocation']={'T':['different']}
            write_artifact(source/'current-plan.json',current)
            with self.assertRaisesRegex(ValueError,'accepted ledger'):prepare(out,source,dataset,config,7200)
