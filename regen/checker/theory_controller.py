"""Shared document tool registry and per-theory Isabelle check controller."""

from copy import deepcopy
import json
from pathlib import Path
import shutil
import threading
from uuid import uuid4

from regen.checker.check_executor import CURRENT_RESOURCES
from regen.checker.check_tasks import TERMINAL, CheckCancelled, check_cancelled
from regen.checker.checker_policy import exports_available, theory_finished, proof_or_refutation_enabled
from regen.execution.proof_commits import digest, durable
from regen.infrastructure.codex_runtime import CodexRuntimeError
from regen.infrastructure.progress_events import emit_event, event_scope, generation_exclusion
from regen.planning.generation_policy import generation_strategy, policy_for
from regen.planning.planning_advice import planning_advice
from regen.planning.proof_workspace_agent import WorkspaceController, workspace_tools, _tool
from regen.planning.theory_outcomes import contract_dispositions_enabled, current_dispositions, pending_contract_ids


def validate_native_selection(proposal):
    """Reject malformed selections before runtime/import preparation starts."""
    if proposal.get('action') not in {'check_theory','check_sketch','probe_helpers','assess_sketch'}:
        return
    for key in ('entry_ids', 'target_entry_ids'):
        if key in proposal:
            ids = proposal[key]
            if (not isinstance(ids, list) or not ids
                    or any(not isinstance(x, str) or not x.strip() for x in ids)
                    or len(set(ids)) != len(ids)):
                raise ValueError(key + ' must be a nonempty unique list of proof IDs')


def _cleanup_all(actions, primary=None):
    """Run every cleanup, even when durable diagnostics or one close fails."""
    errors = []
    for action in actions:
        try:
            action()
        except BaseException as error:
            errors.append(error)
    if errors:
        target = primary if primary is not None else errors.pop(0)
        for error in errors:
            target.add_note('cleanup failed: '+type(error).__name__+': '+str(error))
        if primary is None:
            raise target


def _contract_view(controller, theory=None):
    if not contract_dispositions_enabled(controller.run):
        return {}
    theory = theory or controller.theory
    dispositions = current_dispositions(controller, theory)
    pending = pending_contract_ids(controller, theory)
    return {'contract_outcome_policy':controller.run['contract_outcome_policy'],
            'unresolved_evidence_policy':controller.run.get('unresolved_evidence_policy'),
            'contract_dispositions':{key:{'status':value['status'], 'reason':value['reason'],
                'classification':value['classification'], 'receipt_id':value['receipt']['event_id'],
                'available_as_positive_fact':False} for key,value in dispositions.items()},
            'pending_contract_ids':pending, 'all_contracts_disposed_or_proved':not pending}


def tools(document_mode=False):
    registry = workspace_tools()
    if document_mode:
        registry = [tool for tool in registry if tool['name'] != 'prepare_reuse']
        for tool in registry:
            if tool['name']=='read_theory':
                tool['description']='Read the persistent Isabelle draft, source hash, accepted entries and check feedback.'
                tool['inputSchema']['properties']['if_source_sha256'] = {'type':'string','minLength':1}
                tool['inputSchema']['properties'].update(view={'enum':['summary','full']}, since_cursor={'type':'string','minLength':1}, section={'enum':['workflow','observations','planning_review','planning_advice','feedback']})
            elif tool['name']=='proof_action':
                tool['description']='Edit/check/seal the persistent theory source, or execute a read-only observation.'
        registry.append(_tool('proof_tool_help','Read shared document tool schemas, examples and result semantics without opening a theory or calling Isabelle.',{}))
        registry.extend(tool for tool in tools(False) if tool['name'] in {'get_check_result','wait_checks'})
        waiter = next(tool for tool in registry if tool['name'] == 'wait_checks')
        waiter['description'] = ('Wait until at least one task ends, or cancellation/error interrupts the session. '
            'No unchanged running replies. Use get_check_result for a nonblocking snapshot.')
        waiter['inputSchema']['properties']['timeout']['description'] = (
            'Legacy compatibility field, validated but not a return deadline in document mode. '
            'Native task deadlines and experiment budget still apply.')
        return registry
    text = {'type':'string','minLength':1}
    registry.extend([
        _tool('submit_check','Execute one check serially; wait and return terminal status, result and durable task ID.',
              {'theory':text,'kind':{'enum':['proof_batch','statement','symbol','observe','seal']},
               'proposal':{'type':'object'}},('theory','kind','proposal')),
        _tool('get_check_result','Read a task result without repeating work.', {'task_id':text},('task_id',)),
        _tool('wait_checks','Wait for pending task results when no independent work remains; completed results return immediately.',
              {'task_ids':{'type':'array','items':text,'minItems':1,'maxItems':16},
               'timeout':{'type':'number','minimum':0,'maximum':60}},('task_ids',)),
    ])
    return registry


class TheoryController(WorkspaceController):
    def __init__(self, run_dir, theory, *, resources, executor, document_mode=False,
                 generation_strategy_name='baseline', focus_contract_id=None,
                 stop_at_focus_contract=False, **options):
        if type(stop_at_focus_contract) is not bool:
            raise ValueError('stop_at_focus_contract must be boolean')
        if stop_at_focus_contract and focus_contract_id is None:
            raise ValueError('stop_at_focus_contract requires focus_contract_id')
        self.async_checks = bool(document_mode)
        self._async_snapshots = {}
        self._unannounced_checks = set()
        self._publication_tasks = set()
        self.document_mode = document_mode
        self.generation_strategy = generation_strategy(generation_strategy_name)
        if policy_for(generation_strategy_name).requires_document and not document_mode:
            raise ValueError(generation_strategy_name + ' requires document mode')
        super().__init__(run_dir,theories=[theory],**options)
        self.theory, self.resources, self.executor = theory, resources, executor
        with executor.lock:
            self.task_ids = {key for key,row in executor.records.items()
                             if row['theory']==theory and row['binding'].get('run_id')==self.run['run_id']}
        self._runtime_lock = threading.RLock()
        self._action_lock = threading.RLock()
        self._tool_lock = threading.RLock()
        self._abort_requested = threading.Event()
        self._provider_preparation_error = None
        self.framework_blocked = False
        self.theory_outcome = None
        self.provider_wait = None
        self.theory_switch = None
        self.switchable_theories = [theory]
        self._proof_work_version = 0
        self._proof_work_seen = set()
        self.focus_contract_id = focus_contract_id
        self.stop_at_focus_contract = stop_at_focus_contract
        if focus_contract_id is not None:
            package, state = self._state(theory)
            if (not isinstance(focus_contract_id, str)
                    or focus_contract_id not in {c['contract_id'] for c in package['contracts']}
                    or (focus_contract_id in state['proofs']
                        and not stop_at_focus_contract)):
                raise ValueError('focus_contract_id must identify an unproved fixed contract of the assigned theory')

    def target_contract_green(self):
        if not self.stop_at_focus_contract:
            return False
        _, state = self._state(self.theory)
        return self.focus_contract_id in state.get('proofs', {})

    def _check_session_active(self):
        if self._abort_requested.is_set():
            raise CheckCancelled('File Planner session aborted; no new action may be dispatched')

    def abort_pending(self):
        """Cooperative session-only abort; never wait for the theory tool lock.

        The executor owns cancellation/acceptance linearization. An accepted
        commit is retained even when its tool response can no longer be sent.
        Inspect executor records, not just task_ids: submit may have published a
        task before its caller has registered the returned ID on this controller.
        """
        self._abort_requested.set()
        with self.executor.lock:
            pending = [key for key, row in self.executor.records.items()
                       if row['theory'] == self.theory
                       and row['binding'].get('run_id') == self.run['run_id']
                       and row['status'] not in TERMINAL]
        # Never hold executor.lock while taking a token's acceptance lock.
        _cleanup_all([lambda key=key: self.executor.cancel(key) for key in pending])

    def _observation_state(self, state):
        # Completed receipts are observation authority only, never proof authority.
        from regen.planning.observation_memory import merge, memory_value
        applied = set(memory_value(state,2,[]))
        with self.executor.lock:
            history_rows = [self.executor.get(key) for key in self.task_ids
                    if self.executor.records[key]['status']=='completed'
                    and self.executor.records[key]['kind'] in {'action','symbol'}]
        rows = [row for row in history_rows if row['task_id'] not in applied
            and row.get('result',{}).get('context_revision',
            row.get('binding',{}).get('context_revision',0)) == state.get('context_revision',0)]
        return merge(state,rows,self.executor.root,history_rows=history_rows)

    def _state(self, theory):
        package,state = super()._state(theory)
        if theory == self.theory:
            state = self._observation_state(state)
        return package,state

    def _runtime(self):
        from regen.execution.repository_execution import setup, ProviderPreparationError
        key = (str(self.root),self.theory,self.options['check_timeout'])
        with self._runtime_lock:
            if key in self.runtime_cache:
                cached = self.runtime_cache[key]
                current = cached[3].replay()
                if current and 'context_imports' in current and current['context_imports'] != cached[5]:
                    self.runtime_cache.pop(key)
                    cached[4].close_prefix()
            if key not in self.runtime_cache:
                if self._provider_preparation_error is not None:
                    raise self._provider_preparation_error
                # Document reads initialize providers too, outside CheckExecutor.
                # Bind policy here, before checker construction, so every entry
                # path receives the same admission, thread and build budgets.
                marker = CURRENT_RESOURCES.set(self.resources)
                try:
                    with generation_exclusion('runtime_setup', theory=self.theory):
                        self.runtime_cache[key] = setup(self.root,self.theory,self.options['check_timeout'])
                except ProviderPreparationError as error:
                    # Repeated reads must not silently rebuild a failed provider.
                    # A fresh controller is the explicit retry boundary; neither
                    # cancellation nor candidate RED feedback is latched here.
                    self._provider_preparation_error = error
                    raise
                finally:
                    CURRENT_RESOURCES.reset(marker)
            self.runtime_cache[key][4].document_mode = self.document_mode
            self.runtime_cache[key][4].generation_strategy_name = self.generation_strategy['name']
            self.runtime_cache[key][4].bounded_prefix_cancel_check = self._check_session_active
            return self.runtime_cache[key]

    @staticmethod
    def _public(row):
        from regen.planning.batch_file_planner import compact_feedback
        result = {key:value for key,value in row.items() if key not in {"request"}}
        if "result" in result:
            result["result"] = compact_feedback(result["result"])
        return result

    def _owned(self, task_id):
        row = self.executor.get(task_id)
        if row['theory'] != self.theory or task_id not in self.task_ids:
            raise ValueError('task does not belong to this File Planner session')
        if getattr(self, 'async_checks', False) and row['status'] in TERMINAL:
            with self.executor.lock:
                self._unannounced_checks.discard(task_id)
            return self._consume_task(row, {'kind':row['kind'], 'proposal':row['request']['proposal']})
        return self._public(row)

    def _completion_notices(self):
        """Report terminal receipts once at a foreground tool boundary."""
        from regen.checker.check_executor import WAIT_DISPATCH
        if WAIT_DISPATCH.get() is not None:
            return []  # The parked wait will deliver its own terminal result.
        notices = []
        with self.executor.lock:
            for key in sorted(self._unannounced_checks):
                if self.executor.records[key]['status'] not in TERMINAL:
                    continue
                row = self.executor.get(key)
                result = row.get('result', {})
                notice = {'task_id': key, 'theory': self.theory, 'status': row['status']}
                if 'proof_verdict' in result:
                    notice['proof_verdict'] = result['proof_verdict']
                notices.append(notice)
                self._unannounced_checks.remove(key)
        return notices

    def _pending(self):
        # Scheduling must not re-raise errors from already finished tasks.
        with self.executor.lock:
            return [self._public(deepcopy(self.executor.records[key])) for key in self.task_ids
                    if self.executor.records[key]['status'] not in TERMINAL]

    def _guard_disposed_write(self, proposal):
        """Keep stopped contracts unavailable without rewriting audited requests."""
        if not contract_dispositions_enabled(self.run) or not isinstance(proposal, dict):
            return
        action = proposal.get('action')
        if action not in {'edit_proof','edit_proofs','edit_theory','submit_batch','check_theory',
                          'check_sketch','assess_sketch','probe_helpers','review_sketch'}:
            return
        disposed = set(current_dispositions(self))
        if not disposed:
            return
        selected = set()
        if action == 'edit_proof':
            # Clearing an obsolete failed body is harmless. A disposed slot may
            # remain oops, but must never acquire another candidate proof.
            if str(proposal.get('proof_body', '')).strip() != 'oops':
                selected.add(proposal.get('entry_id'))
        if action == 'edit_proofs':
            selected.update(item.get('entry_id') for item in proposal.get('proofs', [])
                            if isinstance(item, dict) and str(item.get('proof_body', '')).strip() != 'oops')
        if action == 'submit_batch' and isinstance(proposal.get('proofs'), dict):
            selected.update(proposal['proofs'])
        for field in ('entry_ids', 'target_entry_ids'):
            values = proposal.get(field)
            if isinstance(values, list):
                selected.update(value for value in values if isinstance(value, str))
        if action == 'review_sketch':
            selected.add(proposal.get('target_entry_id'))
        if selected & disposed:
            raise ValueError('disposed contracts cannot receive positive proofs or checks: '
                             +', '.join(sorted(selected & disposed)))
        if action == 'edit_theory':
            from regen.planning.theory_document import parse, source_imports
            store, _ = self._document(); current = store.read()
            source = proposal.get('source', current['source'])
            if 'edits' in proposal:
                edits = proposal['edits']
                if not isinstance(edits, list):
                    return  # The ordinary edit validator supplies its exact error.
                for edit in edits:
                    if (not isinstance(edit, dict) or not isinstance(edit.get('old'), str)
                            or not edit['old'] or not isinstance(edit.get('new'), str)
                            or source.count(edit['old']) != 1):
                        return
                    source = source.replace(edit['old'], edit['new'], 1)
            if not isinstance(source, str):
                return
            _, before = parse(current['source'], store.package, store.imports)
            _, after = parse(source, store.package, source_imports(source,store.package['theory']))
            changed = [key for key in disposed if key in after and after[key] != before.get(key)]
            if changed:
                raise ValueError('disposed contract proof slots must stay oops: '+', '.join(sorted(changed)))

    def _framework_block_view(self):
        return {'framework_blocked':True, **getattr(self, '_framework_failure',
                                                   {'failure_scope':'trusted_audit_target'})}

    def handle(self, name, arguments, metadata):
        result = self._handle_tool(name, arguments, metadata)
        if (getattr(self, 'async_checks', False) and isinstance(result, dict)
                and name not in {'get_check_result', 'wait_checks'}):
            # Snapshot publication also needs the tool lock. Inspect terminal
            # receipts only after the foreground edit has released it.
            notices = self._completion_notices()
            if notices:
                result = {**result, 'completed_checks': notices}
        return result

    def _handle_tool(self, name, arguments, metadata):
        if name == 'cancel_check':
            raise ValueError('native check cancellation belongs to the experiment supervisor')
        # Receipt reads do not take the theory-local tool lock.
        mathematical = name in {'proof_action', 'submit_check'}
        if (mathematical and proof_or_refutation_enabled(self.run)
                and arguments.get('proposal', {}).get('action') == 'report_unresolved'):
            raise ValueError('proof-or-refutation-v1 disables report_unresolved: '
                'ordinary proof failures and candidate timeouts leave the contract pending; '
                'repair from feedback or continue another target. Budget exhaustion pauses '
                'the experiment without recording UNKNOWN.')
        if mathematical:
            from regen.planning.provider_waits import current_wait
            waiting = current_wait(self)
            self.provider_wait = waiting if waiting and waiting.get('theory_wait', not waiting['ready']) else None
        if mathematical and getattr(self, 'publication_deferred', None):
            return {'publication_deferred':self.publication_deferred}
        if mathematical and getattr(self, 'theory_switch', None):
            return {'theory_yield':True,'switch':self.theory_switch}
        if mathematical and getattr(self, 'provider_wait', None):
            return {'theory_wait':True, 'provider_wait':self.provider_wait,
                    'notice':'This worker is waiting for provider publication; accepted work is retained.'}
        if mathematical and getattr(self, 'theory_outcome', None):
            return {'theory_stop':True, 'theory_outcome':self.theory_outcome,
                    'notice':'This theory session has stopped; accepted proofs remain unchanged.'}
        if mathematical and getattr(self, 'framework_blocked', False):
            return {**self._framework_block_view(),
                    'notice':'Preserve accepted proofs; this worker requires infrastructure repair.'}
        if self.stop_at_focus_contract and mathematical:
            if self.target_contract_green():
                raise ValueError(
                    'target contract is already journal-accepted; further '
                    'mathematical actions are blocked')
            if arguments.get('proposal', {}).get('action') == 'finish':
                raise ValueError(
                    'target-contract mode does not seal the whole theory')
        if name in {'get_check_result','wait_checks'}:
            result = self._handle(name, arguments, metadata)
            from regen.planning.check_feedback import model_feedback
            return model_feedback({**result, **(self._framework_block_view() if getattr(self, 'framework_blocked', False) else {})})
        with self._tool_lock:
            self._check_session_active()
            if mathematical:
                self._guard_disposed_write(arguments.get('proposal'))
                if arguments.get('proposal',{}).get('action') in {'finish','report_unresolved'}:
                    from regen.planning.review_handoff import require_review_decisions
                    require_review_decisions(self)
            if getattr(self, 'async_checks', False) and mathematical:
                pending = self._pending()
                if pending:
                    proposal = arguments.get('proposal', {})
                    action = proposal.get('action')
                    if action in {'edit_proof', 'edit_proofs'}:
                        protected = set().union(*(self._async_snapshots.get(row['task_id'], {}).get('protected', set()) for row in pending))
                        selected = ({proposal.get('entry_id')} if action == 'edit_proof' else
                                    {item.get('entry_id') for item in proposal.get('proofs', []) if isinstance(item, dict)})
                        if selected & protected or set(proposal) & {'sketches','helper_purposes','notes'}:
                            raise ValueError('entry/context is reserved by a pending check; edit another entry or wait_checks')
                    elif action not in {'read_entry','read_evidence','read_context_index','read_facts','read_diagnostic',
                            'read_attempts','read_proofs','read_queries','query','observe','read_sketch','read_failure',
                            'read_proof_state'}:
                        raise ValueError('native check in flight; edit another proof body, read/query, or wait_checks before structural changes')
            self._completed_action_state = None
            self._helper_attempt = None
            result = self._handle(name, arguments, metadata)
            from regen.planning.check_feedback import model_feedback, raw_feedback_requested
            raw_feedback = raw_feedback_requested(name, arguments)
            if self.document_mode and not raw_feedback:
                from regen.planning.document_interface import public_view
                result = public_view(result)
            if getattr(self, 'framework_blocked', False):
                result = {**result, **self._framework_block_view()}
            from regen.planning.provider_waits import current_wait
            waiting = current_wait(self)
            self.provider_wait = waiting if waiting and waiting.get('theory_wait', not waiting['ready']) else None
            if waiting:
                result = {**result, 'theory_wait':bool(self.provider_wait), 'provider_wait':waiting}
            if getattr(self, 'theory_outcome', None):
                result = {**result, 'theory_stop':True, 'theory_outcome':self.theory_outcome}
            if self.target_contract_green():
                if not isinstance(result, dict):
                    result = {'result': result}
                result = {**result,
                    'target_contract_green': True,
                    'target_contract_id': self.focus_contract_id}
            result = model_feedback(result, raw=raw_feedback)
            if self.document_mode and name == 'read_theory' and arguments.get('theory') == self.theory:
                from regen.planning.workspace_view import incremental
                result = incremental(self, result, arguments)
            return result

    def _document(self, *, state=None):
        from regen.planning.theory_document import DocumentStore
        if state is None:
            package,state = self._state(self.theory)
        else:
            package = self.shared._package(self.theory)
        runtime = self._runtime()
        return DocumentStore(runtime[2]/'document',package,state,runtime[4].imports(),
            allow_import_edits=True, generation_strategy=self.generation_strategy['name']),state

    @staticmethod
    def _uses_native_context(kind, proposal):
        if kind != 'observe':
            return True
        for read in proposal.get('reads', []):
            if read.get('action') == 'resolve_symbols':
                return True
            if read.get('action') == 'query':
                request = read.get('request', {})
                if request.get('goal_query') and request.get('structural_rerank'):
                    return True  # Typed candidate matching elaborates the target natively.
                if request.get('goal_query') or request.get('proof_state_query'):
                    continue  # These retrieve already captured propositions.
                queries = request.get('premise_queries', [request])
                if any(q.get('mode', 'auto') in {'auto', 'definition'} for q in queries):
                    return True  # Such queries may invoke the native term resolver.
        return False

    def _apply_pending_imports(self, runtime, state, directory):
        """One staged context transition at a native operation boundary."""
        store, _ = self._document(state=state)
        document = store.read()
        if not document['imports_pending']:
            return runtime, state, None
        if runtime[3].replay(repair=False) is None:
            # A new draft may choose imports before its first proof request.
            # Establish the same checked fixed scaffold as the ordinary batch
            # entry point before recording the first context revision.
            from regen.planning.batch_file_planner import initialize_batch_state
            state = self._observation_state(initialize_batch_state(runtime))
        from regen.execution.import_revisions import prepare_import_change, commit_import_change
        from regen.execution.import_semantics import check_import_semantics
        from regen.execution.proof_commits import durable
        prepared = None
        committed = False
        try:
            prepared = prepare_import_change(self.root, self.theory,
                document['draft_imports'], self.options['check_timeout'])
            if not prepared['changed']:
                return runtime, state, None
            candidate = prepared['runtime']
            semantics = check_import_semantics(runtime[4], candidate[4], runtime[1])
            durable(directory/'imports-semantics.json', semantics, immutable=True)
            if not semantics['valid']:
                return runtime, state, {'status':'imports_rejected',
                    'stage':semantics.get('stage'), 'semantic_check':semantics,
                    'notice':'Draft retained; the previous effective imports and accepted state are unchanged.'}
            self._check_session_active()
            check_cancelled()
            authority = candidate[3].replay(repair=False)
            new = commit_import_change(candidate, authority,
                {'check':semantics['after']['check'], 'semantic_check':semantics},
                prepared['provider_bindings'])
            committed = True
            # Runtime tuples retain the same document/journal directory; only
            # the checker and provider context are replaced.
            key = (str(self.root), self.theory, self.options['check_timeout'])
            self.runtime_cache[key] = candidate
            self._provider_preparation_error = None
            runtime[4].close_prefix()
            candidate = self._runtime()
            from regen.execution.repository_execution import progress
            progress(self.root)
            return candidate, self._observation_state(new), None
        except (ValueError, KeyError) as error:
            if prepared is not None:
                latest = prepared['runtime'][3].replay(repair=False)
                committed = committed or bool(latest and latest.get('context_revision',0)
                    != state.get('context_revision',0))
            if committed:
                raise  # Never describe an accepted context event as rejected.
            return runtime, state, {'status':'imports_rejected', 'diagnostic':str(error),
                'notice':'Correct the draft imports; no new context was accepted.'}
        finally:
            if prepared is not None and prepared.get('changed'):
                candidate = prepared['runtime']
                if not any(value is candidate for value in self.runtime_cache.values()):
                    candidate[4].close_prefix()

    def _handle(self, name, arguments, metadata):
        if name == 'proof_action' and isinstance(arguments.get('proposal'),dict):
            action=arguments['proposal'].get('action')
            if action in {'wait_for_providers','record_review_decision'}:
                if arguments.get('theory') != self.theory:
                    raise ValueError('only the assigned theory may make a scheduling/review decision')
                if action=='wait_for_providers':
                    from regen.planning.provider_waits import record_wait
                    return record_wait(self,arguments['proposal'],metadata)
                from regen.planning.review_handoff import record_review_decision
                return record_review_decision(self,arguments['proposal'],metadata)
        if (name == 'proof_action' and isinstance(arguments.get('proposal'), dict)
                and arguments['proposal'].get('action') in {'report_unresolved','check_refutation'}):
            if arguments.get('theory') != self.theory:
                raise ValueError('only the assigned theory may report an outcome')
            from regen.planning.theory_outcomes import handle_outcome
            return handle_outcome(self, arguments['proposal'], metadata)
        if self.document_mode and name=='proof_tool_help':
            from regen.planning.document_interface import tool_contracts
            return tool_contracts(run=getattr(self, 'run', None), **arguments)
        if self.document_mode and name=='read_theory' and arguments.get('theory')==self.theory:
            store,state = self._document()
            from regen.planning.batch_file_planner import planner_input
            from regen.planning.document_recall import compact_history_feedback, document_observations
            context = planner_input(self.shared._package(self.theory),state)
            document = store.read()
            advice = planning_advice(self, store, state)
            known_source = arguments.get('if_source_sha256')
            if known_source is not None and (not isinstance(known_source,str) or not known_source):
                raise ValueError('if_source_sha256 must be a nonempty source hash')
            if known_source == document.get('source_sha256'):
                document = {key:value for key,value in document.items() if key != 'source'}
                document['source_unchanged'] = True
            from regen.planning.review_handoff import review_context
            return {'theory':self.theory,'document':document,
                    'planning_review':review_context(self),
                    'context_revision':state.get('context_revision',0),
                    'import_options':{'base_import':self.run['base_import'],
                        'provider_directory':{'tool':'list_workspace','arguments':{}},
                        'notice':'Use the base import alone, or generated import names with certified exports. '
                                 'The next native action validates provider versions and applies the final draft list.'},
                    'accepted_ids':list(state['accepted_order']),
                    'accepted_source_sha256':state.get('document_source_sha256'),
                    'status':state['status'],'feedback':compact_history_feedback(state.get('batch_feedback',{}),state),
                    'observations':document_observations(context,state),
                    **({'planning_advice':advice} if advice else {}),
                    **_contract_view(self)}
        if self.document_mode and name=='read_theory':
            if 'if_source_sha256' in arguments:
                raise ValueError('if_source_sha256 applies only to the assigned draft')
            package,state = self._state(arguments['theory'])
            return {'theory':arguments['theory'], 'status':state['status'],
                    'import_option':self._import_option(package,state),
                    'reference_only':True, 'repository_projection':package['repository_projection'],
                    'declarations':state['graph']['nodes'], 'proofs':state['proofs'],
                    'accepted_ids':state['accepted_order'],
                    'notice':'External accepted snapshot; copy/adapt source and validate in the assigned theory. No external draft is created.'}
        if self.document_mode and name == 'read_generated':
            from regen.planning.document_interface import internal_request
            return super().handle(name, internal_request(arguments), metadata)
        if self.document_mode and name=='proof_action':
            if arguments.get('theory')!=self.theory:
                raise ValueError('only the assigned theory may be edited')
            proposal=arguments['proposal']
            if not isinstance(proposal,dict):
                raise ValueError('proposal must be an object')
            if proposal.get('action') == 'select_helpers':
                raise ValueError('select_helpers was removed; edit any needed helpers and check '
                                 'one or more proof bodies directly with check_theory')
            if proposal.get('action') == 'switch_target':
                if set(proposal) - {'action','entry_id','theory','reason','notes'} or (
                        ('entry_id' in proposal) == ('theory' in proposal)):
                    raise ValueError('switch_target requires exactly one entry_id or theory')
                if not isinstance(proposal.get('reason'), str) or not proposal['reason'].strip():
                    raise ValueError('switch_target requires a concrete reason')
                if self._pending():
                    raise ValueError('wait for current checks before switching')
                store, state = self._document()
                if theory_finished(state['status']):
                    raise ValueError('terminal theory cannot switch work')
                if self.stop_at_focus_contract:
                    raise ValueError('a frozen focus-contract run cannot switch targets')
                current = store.read()
                receipt = {'from_theory':self.theory,'source_sha256':current['source_sha256'],
                           'reason':proposal['reason'],'notes':proposal.get('notes',''),
                           'accepted_ids':list(state['accepted_order']), 'status':'pending_preserved'}
                if 'entry_id' in proposal:
                    key = proposal['entry_id']
                    from regen.planning.provider_waits import runnable_contract_ids
                    if key not in runnable_contract_ids(self):
                        raise ValueError('switch target must be a runnable pending fixed contract')
                    receipt['entry_id'] = key
                else:
                    target = proposal['theory']
                    if target == self.theory or target not in self.switchable_theories:
                        raise ValueError('target theory is outside the ready scheduling scope')
                    package, target_state = self._state(target)
                    providers = self._effective_providers(package,target_state)
                    if (theory_finished(target_state['status']) or any(
                            not exports_available(self._state(t)[1]['status']) for t in providers)):
                        raise ValueError('target theory requires certified providers before switching')
                    receipt['to_theory'] = target
                from regen.infrastructure.workspace_transcript import record_workspace_action
                receipt_id = uuid4().hex
                record_workspace_action(store.root/'switches'/receipt_id/'call',
                    'Switch work without disposing goals',proposal,metadata,theory=self.theory,model=self.model)
                durable(store.root/'switches'/receipt_id/'receipt.json',receipt,immutable=True)
                if 'to_theory' in receipt:
                    import time
                    receipt['time_unix'] = time.time()
                    durable(self.root/'theory-switches'/(receipt_id+'.json'),receipt,immutable=True)
                    self.theory_switch = receipt
                    return {'theory_yield':True,'switch':receipt}
                durable(store.root/'active-target.json',receipt)
                return {'status':'target_switched','switch':receipt,
                        'entry':store.read_entry(receipt['entry_id']),
                        'notice':'All other drafts and GREEN facts remain available. This is scheduling, not UNKNOWN.'}
            if proposal.get('action') == 'read_entry':
                if set(proposal) != {'action','entry_id'}:
                    raise ValueError('read_entry accepts entry_id only')
                store, state = self._document()
                result = store.read_entry(proposal['entry_id'])
                from regen.checker.contract_refutation import refutation_capability
                fixed = next((c for c in store.package['contracts']
                              if c['contract_id'] == proposal['entry_id']), None)
                from regen.execution.result_scope import resolve_result_scope, contract_environment_view
                result['refutation_capability'] = (refutation_capability(fixed,
                    result_scope=resolve_result_scope(self.run)) if fixed else
                    {'can_attempt':False, 'reason':'not_fixed_contract'})
                if fixed:
                    result['result_environment'] = contract_environment_view(self.run, fixed)
                from regen.planning.retrieval_memory import entry_retrieval_memory
                from regen.planning.sketch_readiness import entry_readiness
                result['workflow_readiness']=entry_readiness(store,proposal['entry_id'])
                result['retrieval_memory'] = entry_retrieval_memory(state, proposal['entry_id'],
                    current_entry=result, directory=self.root/'theories'/Path(store.package['file_slot']).stem)
                advice = planning_advice(self, store, state, entry_id=proposal['entry_id'])
                if advice:
                    result['planning_advice'] = advice
                from regen.planning.unresolved_evidence import strict_policy_enabled, eligibility_view
                if strict_policy_enabled(self.run) or proof_or_refutation_enabled(self.run):
                    result['unresolved_eligibility'] = eligibility_view(self, proposal['entry_id'])
                if contract_dispositions_enabled(self.run):
                    result['contract_disposition'] = _contract_view(self)['contract_dispositions'].get(proposal['entry_id'])
                return result
            if proposal.get('action') == 'read_evidence':
                from regen.planning.evidence_reads import evidence_reads
                reads = evidence_reads(proposal)
                if 'index' in proposal:
                    from regen.planning.batch_file_planner import planner_input
                    from regen.planning.document_recall import context_index_page
                    from regen.planning.retrieval_memory import retrieval_index_context
                    package, state = self._state(self.theory)
                    request = dict(reads[0])
                    entry_id = request.pop('entry_id', None)
                    context = (retrieval_index_context(state, entry_id) if entry_id is not None
                               else planner_input(package, state))
                    result = context_index_page(context, request)
                    if entry_id is not None:
                        result['entry_id'] = entry_id
                        if result['next_action']:
                            result['next_action']['entry_id'] = entry_id
                    return result
                # Reuse the existing serial observation transaction and its
                # durable recovery. Public consolidation changes no authority.
                return self._handle(name, {**arguments, 'proposal': {
                    'action': 'observe', 'reads': reads}}, metadata)
            if proposal.get('action') == 'observe' and isinstance(proposal.get('reads'), list):
                from regen.planning.evidence_reads import evidence_reads
                reads = []
                for request in proposal['reads']:
                    if isinstance(request, dict) and request.get('action') == 'read_evidence':
                        if 'index' in request:
                            raise ValueError('read_evidence index is a standalone navigation action')
                        reads.extend(evidence_reads(request))
                    else:
                        reads.append(request)
                proposal = {**proposal, 'reads': reads}
                arguments = {**arguments, 'proposal': proposal}
            if proposal.get('action') == 'read_sketch':
                from regen.planning.sketch_check import read_receipt
                if set(proposal)-{'action','receipt_id','view'}:
                    raise ValueError('read_sketch accepts receipt_id and view only')
                store, _ = self._document()
                view = proposal.get('view', 'summary')
                result = read_receipt(store,proposal.get('receipt_id'), 'full' if view == 'raw' else view)
                if view != 'raw':
                    result['raw_read_action'] = {'action':'read_sketch',
                        'receipt_id':proposal.get('receipt_id'), 'view':'raw'}
                return result
            if proposal.get('action') == 'read_failure':
                from regen.planning.sketch_assessment import read_failure
                if (set(proposal)-{'action','failure_id','view'} or 'failure_id' not in proposal
                        or proposal.get('view', 'summary') not in {'summary','raw'}):
                    raise ValueError('read_failure accepts failure_id and optional view=summary or raw')
                store, _ = self._document()
                result = read_failure(store, proposal['failure_id'])
                if proposal.get('view') != 'raw':
                    result['raw_read_action'] = {'action':'read_failure',
                        'failure_id':proposal['failure_id'], 'view':'raw'}
                return result
            if proposal.get('action') == 'transition_proof':
                from regen.planning.sketch_phases import transition_proof
                from regen.infrastructure.workspace_transcript import record_workspace_action
                if set(proposal) != {'action','source_sha256','failure_id','decision','plan'}:
                    raise ValueError('invalid transition_proof fields')
                store,state = self._document()
                if theory_finished(state['status']): raise ValueError('terminal theory is immutable')
                record_workspace_action(store.root/'workflow'/'calls'/uuid4().hex/'call',
                    'transition_proof',proposal,metadata,theory=self.theory,model=self.model)
                return transition_proof(store,proposal['source_sha256'],proposal['failure_id'],proposal['decision'],proposal['plan'])
            if proposal.get('action') in {'review_sketch','diagnose_failure'}:
                from regen.planning.sketch_workflow import review_sketch, diagnose_failure
                from regen.infrastructure.workspace_transcript import record_workspace_action
                action = proposal['action']
                fields = ({'action','source_sha256','target_entry_id','receipt_id','reviews'}
                          if action == 'review_sketch' else {'action','failure_id','classification','plan'})
                if set(proposal) != fields:
                    raise ValueError('invalid ' + action + ' fields')
                store,state = self._document()
                if theory_finished(state['status']):
                    raise ValueError('terminal theory is immutable')
                record_workspace_action(store.root/'workflow'/'calls'/uuid4().hex/'call',
                    action,proposal,metadata,theory=self.theory,model=self.model)
                return (review_sketch(store,proposal['source_sha256'],proposal['target_entry_id'],
                        proposal['receipt_id'],proposal['reviews']) if action == 'review_sketch' else
                        diagnose_failure(store,proposal['failure_id'],proposal['classification'],proposal['plan']))
            if proposal.get('action') == 'read_context_index':
                from regen.planning.batch_file_planner import planner_input
                from regen.planning.document_recall import context_index_page
                package,state = self._state(self.theory)
                return context_index_page(planner_input(package,state),proposal)
            if proposal.get('action') not in {'edit_theory','edit_proof','edit_proofs','check_theory','check_sketch','probe_helpers','assess_sketch','finish'}:
                from regen.planning.document_interface import internal_request
                proposal = internal_request(proposal)
                arguments = {**arguments, 'proposal':proposal}
            allowed = {'edit_theory','edit_proof','edit_proofs','check_theory','check_sketch','probe_helpers','assess_sketch','finish','observe','query','read_facts',
                       'read_proofs','read_attempts','read_queries','read_diagnostic',
                       'read_proof_state','resolve_symbols'}
            if proposal.get('action') not in allowed:
                raise ValueError('document mode requires source edits/checks, not legacy graph actions')
            if proposal.get('action') in {'edit_theory','edit_proof','edit_proofs'}:
                from regen.infrastructure.workspace_transcript import record_workspace_action
                store,state=self._document()
                if theory_finished(state['status']):
                    raise ValueError('terminal theory is immutable')
                prefix=store.root/'edits'/uuid4().hex/'call'
                record_workspace_action(prefix,'Persistent theory source edit',proposal,metadata,
                                        theory=self.theory,model=self.model)
                edit = {'edit_proof':store.edit_proof, 'edit_proofs':store.edit_proofs, 'edit_theory':store.edit}[proposal['action']]
                return edit(proposal,{'transcript_prefix':str(prefix)})
            if proposal.get('action')=='finish':
                store,state=self._document()
                current=store.read()
                dispositions = current_dispositions(self)
                if dispositions:
                    from regen.planning.theory_document import parse
                    _, draft_proofs = parse(current['source'], store.package, store.imports)
                    if (proposal.get('source_sha256') != current['source_sha256']
                            or pending_contract_ids(self)
                            or any(draft_proofs.get(key) != value for key,value in state['proofs'].items())):
                        raise ValueError('partial export requires every fixed contract proved/disposed and preserves every accepted proof')
                elif (proposal.get('source_sha256')!=current['source_sha256'] or current['open_ids']):
                    raise ValueError('seal requires the current source hash and complete proof bodies with no open slots')
        if self.document_mode and name == 'prepare_reuse':
            raise ValueError('read_generated and copy source entries into the document for fresh checking')
        if name == 'list_workspace':
            if arguments.get('assigned_only') is True:
                package,state = self._state(self.theory)
                ready = self._theory_readiness(self.theory,package=package,state=state)
                return {'run_id':self.run['run_id'],'assigned_theory':self.theory,
                    'status':state['status'],'contract_count':len(package['contracts']),
                    'accepted_entry_count':len(state['proofs']),
                    'required_imports':self._effective_providers(package,state),
                    'ready_for_proof_action':ready['ready_for_proof_action'],
                    'unsealed_providers':ready['unsealed_providers'],
                    **_contract_view(self),
                    'assigned_writer_count':1,'theory_tool_execution':'snapshot-async-v1',
                    'switchable_theories':list(self.switchable_theories),
                    'notice':'Read this theory for exact goals/draft and feedback. list_workspace '
                             'lists other theories on demand; list_generated/read_generated expose '
                             'reference-only material. Effective checked imports govern legal facts; '
                             'pending draft imports apply at the next native action.'}
            result = super().handle(name,arguments,metadata)
            result.pop('worker_count', None)
            result['assigned_theory'] = self.theory
            result['assigned_writer_count'] = 1
            result['switchable_theories'] = list(self.switchable_theories)
            result['theory_tool_execution'] = 'snapshot-async-v1' if getattr(self, 'async_checks', False) else 'serial'
            result['max_parallel_theories'] = self.executor.worker_capacity
            result.update(self.resources.policy)
            result['check_tasks'] = [{key:row[key] for key in ('task_id','kind','status')}
                                     for row in (self.executor.get(task) for task in sorted(self.task_ids))]
            return result
        if name == 'submit_check':
            if self.document_mode:
                raise ValueError('document mode uses check_theory through proof_action')
            return self.submit(arguments, metadata)
        if name == 'get_check_result':
            return self._owned(arguments['task_id'])
        if name == 'wait_checks':
            for key in arguments['task_ids']:
                self._owned(key)
            if self.document_mode:
                timeout = arguments.get('timeout', 30)
                if type(timeout) not in (int, float) or not 0 <= timeout <= 60:
                    raise ValueError('legacy timeout must be between 0 and 60')
                self.executor.wait_until_result(arguments['task_ids'], check_active=self._check_session_active)
            else:
                self.executor.wait(arguments['task_ids'],timeout=arguments.get('timeout',30))
            return {'tasks':[self._owned(key) for key in arguments['task_ids']]}
        if name == 'proof_action':
            if arguments.get('proposal',{}).get('action') == 'pause':
                raise ValueError('continue local exploration; report an external blocker or unresolved outcome in the final response')
            action = arguments['proposal'].get('action')
            kind = {'submit_batch':'proof_batch','check_theory':'proof_batch','check_sketch':'sketch','probe_helpers':'sketch','assess_sketch':'sketch',
                    'finish':'seal','resolve_symbols':'symbol'}.get(action,'observe')
            proposal = arguments['proposal']
            if kind == 'observe' and action != 'observe':
                proposal = {'action':'observe','reads':[proposal]}
            row = self.submit({'theory':arguments['theory'],'kind':kind,'proposal':proposal},metadata)
            if row.get('error_type') == 'NativePreparationError':
                from regen.checker.check_tasks import NativePreparationError
                raise NativePreparationError(row.get('diagnostic','native prefix preparation failed'))
            publication = ({'publication_handoff':row['publication_handoff']}
                           if 'publication_handoff' in row else {})
            if row['status'] != 'completed':
                return {'status':row['status'],'task_id':row['task_id'],
                        'diagnostic':row.get('diagnostic',''), **publication}
            return {**self._public(row)['result'],'task_id':row['task_id'], **publication}
        return super().handle(name, arguments, metadata)

    def submit(self, arguments, metadata):
        """Return a durable receipt immediately for snapshot-backed checks."""
        with self._tool_lock:
            row = self._submit_task(arguments, metadata)
            if getattr(self, 'async_checks', False) and arguments['kind'] in {'proof_batch', 'sketch'}:
                if row['status'] in TERMINAL:
                    with self.executor.lock:
                        self._unannounced_checks.discard(row['task_id'])
                    return self._consume_task(row, arguments)
                with self.executor.lock:
                    self._unannounced_checks.add(row['task_id'])
                return self._public(row)
            manager = getattr(self, 'publication_manager', None)
            if manager is not None and arguments['kind'] == 'seal':
                from regen.planning.publication_admission import publication_ready
                if publication_ready(self):
                    self.managed_publication = manager.adopt(self.theory, row)
                    self._managed_publication_arguments = deepcopy(arguments)
                    return {**row, 'status':'publication_pending', 'publication_handoff':self.managed_publication}
            while row['status'] not in TERMINAL:
                row = self.executor.wait([row['task_id']], timeout=30)[0]
            result = self._consume_task(row, arguments)
            return result

    def complete_publication(self):
        task_id = self.managed_publication['task_id']
        row = self.executor.get(task_id)
        while row['status'] not in TERMINAL:
            row = self.executor.wait([task_id], timeout=1)[0]
        return self._consume_task(row, self._managed_publication_arguments)

    def _consume_task(self, row, arguments):
        if row.get('error_type') == 'ImplementationChangedError':
            from regen.checker.check_tasks import ImplementationChangedError
            raise ImplementationChangedError(row.get('diagnostic', 'frozen execution code changed'))
        if row.get('error_type') == 'ProviderPreparationError':
            from regen.execution.repository_execution import ProviderPreparationError
            raise ProviderPreparationError(row.get('diagnostic', 'provider preparation failed'))
        if row.get('error_type') == 'CodexRuntimeError':
            # Executor receipts retain only the exception type and message.
            # Restore the infrastructure type before the session boundary:
            # an unavailable/untrusted runtime is not candidate feedback.
            raise CodexRuntimeError(row.get('diagnostic', 'trusted Codex runtime unavailable'))
        if row.get('error_type') == 'NativePreparationError':
            from regen.checker.check_tasks import NativePreparationError
            raise NativePreparationError(row.get('diagnostic', 'native execution infrastructure failed'))
        if row.get('error_type') == 'NativeCleanupError':
            from regen.checker.check_tasks import NativeCleanupError
            raise NativeCleanupError(row.get('diagnostic', 'native worker disposal unconfirmed'))
        if row.get('error_type') == 'RecoverableNativePreparationError':
            from regen.checker.check_tasks import RecoverableNativePreparationError
            error = RecoverableNativePreparationError(
                row.get('diagnostic', 'native worker unavailable'), **row['native_recovery'])
            error.read_receipt(self.root)
            raise error
        self._record_proof_work(row, arguments)
        if (row['status'] == 'completed' and arguments.get('kind') == 'seal'
                and row['task_id'] in self._publication_tasks):
            package, state = self._state(self.theory)
            from regen.planning.publication_admission import publication_ready
            if (publication_ready(self) and not theory_finished(state['status'])
                    and not getattr(self, 'framework_blocked', False)):
                # Publication failure is not a new mathematical goal. End this
                # session immediately; the scheduler can run independent theories.
                receipt = {'theory':self.theory, 'task_id':row['task_id'],
                    'reason':'publication_check_failed', 'accepted_ids':list(state['accepted_order']),
                    'accepted_state_preserved':True, 'draft_preserved':True}
                durable(self.root/'publication-deferred'/(row['task_id']+'.json'),receipt,immutable=True)
                self.publication_deferred = receipt
                row = deepcopy(row)
                row['result'] = {**row.get('result',{}), 'publication_deferred':receipt,
                    'notice':'Accepted proofs and draft are retained. Publication needs repair; '
                             'release this worker for other ready theories.'}
        return self._public(row)

    def _record_proof_work(self, row, arguments):
        # Only trusted checker output for a new candidate counts. Reads, edits,
        # invalid requests and identical retries do not keep a theory slot alive.
        if row.get('status') != 'completed' or arguments.get('kind') not in {'proof_batch','sketch','statement','refutation'}:
            return
        def checked(value):
            if isinstance(value, dict):
                if (value.get('framework_blocked')
                        or value.get('cached_failure')
                        or value.get('failure_scope') not in (None, '', 'candidate', 'proof-search')
                        or value.get('verdict') == 'infrastructure_error'):
                    return False
                return (value.get('verdict') in {'green','red','timeout'}
                        or any(checked(item) for item in value.values()))
            return isinstance(value, list) and any(checked(item) for item in value)
        full = self.executor.get(row['task_id'])
        if not checked(full.get('result')):
            return
        proposal = {k:v for k,v in arguments['proposal'].items() if k not in {'reason','notes'}}
        fingerprint = digest({'proposal':proposal, 'binding':full.get('binding')})
        if fingerprint not in self._proof_work_seen:
            self._proof_work_seen.add(fingerprint)
            self._proof_work_version += 1

    def _submit_task(self, arguments, metadata):
        self._check_session_active()
        if arguments['theory'] != self.theory:
            raise ValueError('only the assigned theory may be checked or modified')
        kind, proposal = arguments['kind'], deepcopy(arguments['proposal'])
        validate_native_selection(proposal)
        helper_attempt = deepcopy(getattr(self, '_helper_attempt', None))
        expected = {'proof_batch':'submit_batch','seal':'finish','statement':'submit_batch','sketch':'check_sketch',
                    'symbol':'resolve_symbols','observe':'observe'}
        if kind not in expected or (proposal.get('action') != expected[kind]
                and not (kind=='proof_batch' and proposal.get('action')=='check_theory')
                and not (kind=='sketch' and proposal.get('action') in {'probe_helpers','assess_sketch'})):
            raise ValueError('check kind and proposal action disagree')
        if 'notes' in proposal and not isinstance(proposal['notes'],str):
            raise ValueError('notes must be a string')
        if kind == 'statement' and proposal.get('proofs'):
            raise ValueError('statement task must not contain proof bodies')
        if kind == 'seal' and self._pending():
            raise ValueError('wait for outstanding checks before seal changes build outputs')
        if any(row['kind']=='seal' for row in self._pending()):
            raise ValueError('seal is in flight; its frozen build inputs are exclusive')
        package, snapshot = self._state(self.theory)
        row = self._theory_readiness(self.theory, package=package, state=snapshot)
        if not row['ready_for_proof_action']:
            raise ValueError('theory is not ready for checks: '+json.dumps(row['unsealed_providers']))
        binding = {key:snapshot.get(key) for key in ('graph','proofs','accepted_order','context_revision','context_imports')}
        binding = {'state_sha256':digest(binding),'run_id':self.run['run_id'],
                   'package_sha256':package['package_payload_sha256'],
                   'context_revision':snapshot.get('context_revision',0)}
        metadata = deepcopy(metadata)
        task_id = digest({'thread':metadata['thread_id'],'turn':metadata['turn_id'],
                          'call':metadata['call_id'],'theory':self.theory})

        # Retransmission must return the original receipt, even if acceptance
        # has since advanced the live state. Never create a second snapshot.
        with self.executor.lock:
            previous = self.executor.records.get(task_id)
            if previous is not None:
                expected_kind = 'action' if kind == 'observe' else kind
                if (previous['theory'] != self.theory or previous['kind'] != expected_kind
                        or previous['request'] != {'proposal':proposal, 'metadata':metadata}):
                    raise ValueError('task identity reused with different input')
                self.task_ids.add(task_id)
                return self._public(self.executor.get(task_id))

        document_snapshot = None
        inline_read = self.async_checks and kind == 'observe' and not self._uses_native_context(kind, proposal)
        if getattr(self, 'async_checks', False) and self._pending() and self._uses_native_context(kind, proposal):
            raise ValueError('native check in flight; wait_checks before another native operation; static queries remain available')
        if getattr(self, 'async_checks', False) and kind in {'proof_batch', 'sketch'}:
            from regen.planning.async_document import DocumentSnapshot
            from regen.planning.theory_document import parse
            store, _ = self._document(state=snapshot)
            source = store.checked_source(proposal.get('source_sha256'))
            entries, bodies = parse(source, package, store.imports)
            selected = proposal.get('entry_ids', proposal.get('target_entry_ids', list(bodies)))
            # Sketch admission can touch helpers and parent: reserve all existing
            # proof bodies, but allow filling independent open slots.
            protected = set(snapshot['proofs']) | set(selected)
            if kind == 'sketch':
                protected |= set(bodies)
            destination = self.executor.root / task_id / 'document-snapshot'
            document_snapshot = DocumentSnapshot(store.root, destination)
            self._async_snapshots[task_id] = {'protected':protected, 'snapshot':document_snapshot}

        def execute_inner(directory):
            marker = CURRENT_RESOURCES.set(self.resources)
            try:
                self._check_session_active()
                with event_scope(directory,run_id=self.run['run_id'],theory=self.theory,task_id=task_id):
                    emit_event('check_task_started',kind=kind)
                    runtime = self._runtime()
                    check_cancelled()
                    expected_state = binding['state_sha256']
                    if self.document_mode and self._uses_native_context(kind, proposal):
                        with self._action_lock:
                            _, current_state = self._state(self.theory)
                            actual = digest({key:current_state.get(key) for key in
                                ('graph','proofs','accepted_order','context_revision','context_imports')})
                            if actual != binding['state_sha256']:
                                raise ValueError('submitted candidate context is stale')
                            if proposal.get('action') in {'check_theory','check_sketch','assess_sketch','probe_helpers','finish'}:
                                store, _ = self._document(state=current_state)
                                store.checked_source(proposal.get('source_sha256'))
                            runtime, snapshot_after, rejected = self._apply_pending_imports(
                                runtime, current_state, directory)
                            if rejected is not None:
                                return rejected
                            # The context change is an independently validated
                            # journal event within this same tool request.
                            expected_state = digest({key:snapshot_after.get(key) for key in
                                ('graph','proofs','accepted_order','context_revision','context_imports')})
                    else:
                        snapshot_after = snapshot
                    if kind in {'proof_batch','seal','sketch'}:
                        with self._action_lock:
                            # Read-only observations never mutate this accepted snapshot.
                            _, now = self._state(self.theory)
                            actual = digest({key:now.get(key) for key in
                                ('graph','proofs','accepted_order','context_revision','context_imports')})
                            # Initial scaffold creation happens inside proof_action below.
                            if actual != expected_state:
                                raise ValueError('submitted candidate context is stale')
                            runtime[4].work_dir = directory/'isabelle'
                            runtime[4].work_dir.mkdir(exist_ok=True)
                            from regen.planning.observation_memory import task_order
                            self._action_observation_order = task_order(self.executor.get(task_id))
                            if kind == 'sketch':
                                from regen.planning.sketch_check import check_groups
                                from regen.infrastructure.workspace_transcript import record_workspace_action
                                probing = proposal['action'] == 'probe_helpers'
                                selectors = 'entry_ids' if probing else 'target_entry_ids'
                                if set(proposal)-{'action','source_sha256',selectors}:
                                    raise ValueError('check_sketch accepts source_sha256 and target_entry_ids only')
                                store, _ = self._document(state=now)
                                label = ('Native sketch structural assessment' if proposal['action']=='assess_sketch'
                                         else 'Native helper probes' if probing else 'Conditional sketch check')
                                record_workspace_action(directory/'call', label,
                                    proposal, metadata, theory=self.theory, model=self.model)
                                if proposal['action'] == 'assess_sketch':
                                    from regen.planning.sketch_assessment import assess_sketch
                                    result = assess_sketch(runtime[4],store,proposal.get('source_sha256'),proposal.get('target_entry_ids'))
                                elif probing:
                                    from regen.planning.sketch_workflow import probe_helpers
                                    result = probe_helpers(runtime[4],store,proposal.get('source_sha256'),proposal.get('entry_ids'))
                                else:
                                    result = check_groups(runtime[4], store, proposal.get('source_sha256'),
                                        proposal.get('target_entry_ids'))
                            else:
                                result = super(TheoryController,self).proof_action(
                                    {'theory':self.theory,'proposal':proposal},metadata,
                                    state_snapshot=now, helper_attempt=helper_attempt)
                            blocked = next((value for value in (result, result.get('feedback', {}))
                                            if value.get('framework_blocked')), None)
                            if blocked is not None:
                                self.framework_blocked = True
                                self._framework_failure = {key:blocked[key] for key in
                                    ('failure_scope','native_failure_stage','diagnostic') if key in blocked}
                                self._framework_failure.setdefault('failure_scope','trusted_audit_target')
                    else:
                        result = self._observe(kind,proposal,snapshot_after,package,directory)
                        result['context_revision'] = snapshot_after.get('context_revision',0)
                    emit_event('check_task_result_ready',kind=kind)
                    return result
            finally:
                try:
                    emit_event('check_task_stopped', kind=kind, theory=self.theory,
                               task_id=task_id, run_id=self.run['run_id'])
                finally:
                    CURRENT_RESOURCES.reset(marker)

        def execute(directory):
            if document_snapshot is None:
                return execute_inner(directory)
            try:
                with document_snapshot.activate():
                    return execute_inner(directory)
            finally:
                with self._tool_lock:
                    document_snapshot.publish_feedback()

        self._check_session_active()
        result = self.executor.submit(kind='action' if kind=='observe' else kind,
            theory=self.theory,binding=binding,request={'proposal':proposal,'metadata':metadata},
            execute=execute,owner=None if inline_read else self.theory,task_id=task_id, inline=inline_read)
        with self.executor.lock:
            self.task_ids.add(result['task_id'])
            if kind == 'seal':
                self._publication_tasks.add(result['task_id'])
        # Cover an abort between the final pre-submit check and registration.
        # An already accepted task may decline cancellation; never roll it back.
        if self._abort_requested.is_set():
            result = self.executor.cancel(result['task_id'])
        return self._public(result)

    def _observe(self, kind, proposal, snapshot, package, directory):
        from regen.checker.isabelle_node_checker import IsabelleChecker
        from regen.execution.proof_batches import prepare_batch
        from regen.planning.batch_file_planner import execute_query
        from regen.planning.planner_workspace import read_observation, observe
        run, _, theory_dir, _, original, _ = self._runtime()
        # Read-only tasks get their own checker/cache/output; immutable providers are copied,
        # heaps are mounted read-only. Seal is barred until these tasks finish.
        generated = directory/'generated'
        generated.mkdir(exist_ok=True)
        for path in original.generated_dir.iterdir():
            if path.suffix == '.thy' or path.name == 'ROOT':
                shutil.copy2(path,generated/path.name)
        checker = IsabelleChecker(original.run_dir,directory/'isabelle',
            image=original.image,architecture=original.architecture,timeout=original.timeout,
            previous_theories=list(original.previous_theories),generated_dir=generated,
            heaps_dir=original.heaps_dir,l4v_dir=original.l4v_dir,
            semantic_workspace=original.semantic_workspace,base_session=original.base_session,
            base_import=original.base_import,base_catalog=original.base_catalog,
            isabelle_dir=original.isabelle_dir,import_all_previous=original.import_all_previous,
            complete_context_policy=getattr(original, 'complete_context_policy', 'isolated-v1'))
        checker.declaration_environment = digest(run)
        # Keep task-local outputs and caches, but route supported observations
        # through the original process under its action lock and native lease.
        # Closing this task-local checker must never close the borrowed owner.
        checker._observation_owner = original
        checker._observation_lock = self._action_lock
        command = checker._command
        def readonly(*args, **kwargs):
            return [value+',readonly' if value.startswith('type=bind,') and value.endswith('dst=/root/.isabelle/heaps')
                    else value for value in command(*args,**kwargs)]
        checker._command = readonly
        try:
            if kind == 'statement':
                candidate = prepare_batch(package,snapshot,{key:value for key,value in proposal.items() if key not in {'action','notes','workspace'}})
                if 'workspace' in proposal:
                    from regen.planning.planner_workspace import validate_workspace
                    validate_workspace(snapshot,proposal['workspace'],candidate_nodes=candidate['graph']['nodes'])
                return {'check':checker.check_graph(candidate['graph']), 'proofs_checked':False,
                        'committed':False,'context_sha256':digest(snapshot['graph'])}
            # Retrieval resolves failure evidence and sealed imports relative to the
            # owning theory; only its audit output belongs in the task directory.
            query_context = theory_dir/'batch-requests'/directory.name
            query = lambda request,index: execute_query(run,package,snapshot,checker,query_context,
                request,index,audit_directory=directory)
            if kind == 'observe':
                return observe(theory_dir,snapshot,proposal,checker,query_handler=query)
            return read_observation(theory_dir,snapshot,proposal,checker,query_handler=query)
        finally:
            checker.close_prefix()

    def close(self):
        def drain():
            for key in list(self.task_ids):
                while self.executor.get(key)['status'] not in TERMINAL:
                    self.executor.wait([key],timeout=1)
        _cleanup_all([*(lambda key=key: self.executor.cancel(key) for key in list(self.task_ids)),
                      drain, super().close])
