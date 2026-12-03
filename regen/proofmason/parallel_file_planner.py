"""Parallel theory agents with snapshot-backed asynchronous document checks.

The task executor persists receipts and shares native capacity across theories.
Document checks return task receipts; only the controller owns accepted state.
"""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from copy import deepcopy
from contextvars import copy_context
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import threading
from time import monotonic
from uuid import uuid4

from regen.execution.check_executor import CheckExecutor, NativeResources, CURRENT_RESOURCES
from regen.checker.theory_controller import (
    TheoryController, tools, validate_native_selection, _cleanup_all, _contract_view,
)
from regen.execution.check_tasks import TERMINAL, CheckCancelled, check_cancelled
from regen.execution.proof_commits import digest, durable
from regen.execution.checker_policy import exports_available, theory_finished, proof_or_refutation_enabled
from regen.infrastructure.codex_runtime import CodexRuntimeError, runtime_verified_settings
from regen.infrastructure.private_auth_home import clean_codex_home
from regen.infrastructure.progress_events import event_scope, emit_event, generation_exclusion, observe_events
from regen.infrastructure.generation_monitor import GenerationMonitor
from regen.planning.proof_workspace_agent import WorkspaceController, workspace_tools, _tool
from regen.planning.planning_advice import ADVICE_INSTRUCTIONS, planning_advice
from regen.planning.theory_outcomes import (
    contract_dispositions_enabled, current_dispositions, pending_contract_ids,
)

INSTRUCTIONS = '''You are the continuing File Planner for the ONE assigned theory.
Own its proof graph and work normally until a verified finish/seal. Freely explore
contracts, helpers and coherent proof batches inside this theory. Ordinary proof
failure is feedback. Fixed contracts are not assumed true or provable: preserve them
and report unresolved work or submit a checked refutation when appropriate.
Other theories have separate agents. Their work is readable as reference only.
No arbitrary shell/files/ML or removed human proofs are available. Preserve fixed
contracts and accepted proofs. Copied helpers require normal target checking.
Use submit_check(theory,kind,proposal) to execute one operation and wait for its result:
  proof_batch: proposal is the existing submit_batch action (including graph/reuse edits).
  seal: proposal is {"action":"finish"}.
  statement: proposal is a submit_batch graph patch with no proofs; it checks declarations only.
  symbol: proposal is a resolve_symbols action.
  observe: proposal is an observe action with independent reads, including query.
A statement success is NOT a proof or a graph commit. All tools within this
File Planner execute serially: submit_check returns a terminal task status and
its result, not a background job to overlap with another action. Proof batches
may contain multiple proofs checked in dependency order. Other theories can run
in parallel. Use read_theory and read_generated for direct reads; prepare_reuse
returns a source receipt, not GREEN.
Use get_check_result and wait_checks to reread durable task receipts.
Completed results do not require another wait. The experiment supervisor owns
native deadlines and cancellation. proof_action uses the same serial execution path.
Read failures and continue revising; do not assume unchanged failed candidates work.
Before ending, seal the theory or use proof_action report_unresolved/check_refutation.
A final message alone is neither a seal nor a checked refutation. An unresolved outcome
preserves the accepted prefix and releases this worker for other dependency-ready theories.
'''


DOCUMENT_INSTRUCTIONS = '''You are the continuing File Planner for ONE Isabelle theory, using a persistent source workspace.
Read the assigned theory with read_theory. Its document.source is the editable .thy draft.
Implement the fixed goals by editing this file: batch several proofs, add/remove/reorder
helper declarations, check the current version, then revise using Isabelle feedback.
Use explicit sketches groups, without legacy proof-DAG, route or scheduling JSON. File order determines
which earlier proven declarations are available; oops slots export no theorem.

The harness owns pending native progress. Do not emit periodic "still waiting"
messages or request another check while one is running. Report a new diagnostic
or a concrete next action instead. Native progress stages and last-command
locations are diagnostic only, never accepted proof or reusable premises.
After a missing native response, one fresh-worker retry may distinguish worker
failure from a candidate stall. If it again returns no localized verdict, use
a short helper probe or a shortened diagnostic proof prefix before another full
candidate. Change the earliest unconfirmed step, not an unexecuted downstream
tactic. Keep the full candidate saved; diagnostic fragments never establish GREEN.

Use proof_action(theory, proposal):
{"action":"read_entry","entry_id":"stable entry ID"}
Read one entry's proof_body and expected_hash without rereading the complete draft.
Its retrieval_memory restores explicitly target-bound queries and complete recalled
candidates, with read_evidence navigation for older items. Global unbound queries
are kept separate. Retrieved or previously read facts are not proof authority.
For proof-only changes prefer:
{"action":"edit_proof","entry_id":"stable entry ID","proof_body":"complete replacement proof","expected_hash":"hash from read_entry or current source_sha256"}
expected_hash binds the whole current document. The harness preserves the entry's
declaration, context and markers. Read the current entry again after a stale-hash
rejection. Saving a proof body is not acceptance; check the returned source hash.
For multiple proof-only changes use one atomic batch at a common document version:
{"action":"edit_proofs","expected_hash":"current source hash","proofs":[{"entry_id":"ID","proof_body":"by simp"}]}
All edits validate before one save; any invalid or protected entry rejects the whole batch.
Use the returned source_sha256 and entry_ids for check_theory. Saving is not GREEN.
For helper declarations, ordering or other structural changes use:
{"action":"edit_theory","base_sha256":"hash from read_theory","edits":[{"old":"unique exact text","new":"replacement"}]}
Or replace the complete file using source instead of edits. Edits are sequential. Saving
performs boundary/hygiene checks, not Isabelle validation. Failed proof drafts persist.
Edit rejections report details with the failing zero-based edit_index, match_count
and source positions where available. Correct the indicated edit against the current
entry instead of repeating an ambiguous replacement or changing fixed declarations.
{"action":"check_theory","source_sha256":"current saved hash","reason":"what changed"}
Optional entry_ids selects several proof updates while retaining every accepted proof.
Multiple new bodies are checked separately in source order; other open slots are oops.
Each successful body commits independently; ordinary failure does not skip later entries.
Read entry_results for each result. Already-GREEN rewrites require whole-context revalidation.
Use switch_target with entry_id and reason to move to another pending contract without losing drafts.
Use switch_target with theory and reason to yield to a ready theory; pending goals remain pending.
A theory yield releases its resident native worker; resume may rebuild the certified prefix.
{"action":"check_sketch","source_sha256":"current saved hash","target_entry_ids":["parent ID"]}
Explicit sketches groups on edit_theory contain target_entry_id and helper_ids.
This diagnostic checks the consumer with precisely those helpers temporarily admitted;
conditional_closed never proves a helper or the parent and never publishes a fact.
This checks all supplied proof bodies in file order. A successful version is atomically
accepted only if it retains every previously accepted entry. A GREEN diagnostic draft
with removed proofs/helpers or oops replacing accepted bodies returns draft_checked;
it does not publish proofs or replace the accepted version. Restore the missing entries
(read_evidence with proof refs retrieves accepted bodies), then check the complete draft. Unchanged accepted
prefixes are reused. Editing/reordering accepted bodies rechecks the affected suffix.
read_theory defaults to the draft, current feedback and navigation to larger context sections.
Use view="full" to expand all sections, or section="planning_review"/"workflow"/
"observations"/"planning_advice"/"feedback" for exact requested content.
Pass since_cursor from the last response of that view to receive changed top-level fields
and removed keys. Replace changed fields in full. cursor_reset means use the new snapshot.
A source hash is not a state cursor: checks can finish without changing source.
You may edit a failed draft directly.
Pass if_source_sha256 to read_theory when you already hold that exact source; an unchanged
draft then returns source_unchanged=true without repeating its text. Omit the hash to
retrieve the complete source. Observation indexes are paginated; use the returned
read_evidence index actions for older fact/query addresses, not repeated whole-file reads.
Historical reads default to summaries. Use list_attempts with an entry_id to navigate
failed history, then read_attempt or read_attempts with view="full" for exact evidence.
Do not scan request numbers blindly. read_theory section="observations" restores notes, recent actions and
target navigation, not all selected historical draft bodies. A batch containing an
entry does not prove that entry failed; follow checker_failed_entry_ids when available.
{"action":"finish","source_sha256":"current complete draft hash"}
Finish checks any pending complete draft, then runs complete-theory verification,
semantic audit and build. Every fixed goal and retained helper must pass before seal.
A final message is not a seal.

Preserve the theory name, fixed contract identity markers, exact statements and contexts.
To change imports, use edit_theory with base_sha256 and imports (a complete ordered
list), instead of source/edits. Draft edits accumulate without rebuilding Isabelle.
At the next native check the harness applies the final list, checks provider versions
and fixed target meanings, and revalidates proofs in that context. Use the base import
or certified generated provider imports. read_theory exposes the base import and
the provider directory; list_workspace and reads of another theory expose exact
import names and whether certified exports exist. Never import the current theory.
Old proof bodies are retained, but old-context GREEN is not current proof authority.
finish can check a complete pending draft before the full seal. Published theories
are immutable. An accepted native refutation also pins its certified imports;
refutation recertification in another environment is not supported. Plain reads
do not apply pending imports.
The REGEN-BEGIN metadata has only id, role (contract/helper/theorem), context (an available
context list). REGEN-PROOF separates declaration and proof; REGEN-END closes the entry.
A helper is an ordinary named lemma entry with a unique ID/name. Copy a block layout,
choose its statement and context, and place it before consumers. No intended-consumer list
is required in source markers. Optional helper_purposes notes may be attached to
edit_theory, outside the .thy source: {"helper_id":{"contract_id":"fixed goal ID",
"gap":"specific condition or proof step","expected_use":"where in the target proof",
"remaining_gap":"what remains; write none if nothing"}}. Update these notes when
the purpose changes or feedback reveals a remaining gap. To update notes alone,
submit the unchanged source with the current base_sha256. After trying the helper
in a non-oops target body, optionally add used_in_target with the exact use location.
This is a reported attempt, not native dependency evidence or target success.
read_theory returns these notes; accepted status is derived from committed proofs.
Missing notes are reminders, never a reason to stop proving. Use checked sketches to revisit
the target after useful helper progress; do not build a scheduling DAG.
Context commands must match the marker list and close before REGEN-END.
Use a sole oops for an unfinished proof; never sorry, axioms, ML or hidden declarations.
Isabelle decides candidate validity; uncertainty or lack of a recalled example is not a
reason to prohibit a trial. Keep useful local proofs in the shared file.

Document checks run asynchronously; other theories have separate agents.
Read external generated material with list_generated/read_generated. Unsealed/unimported
facts are references only; copy helpers into this draft and validate in the target context.
Retain legal premise search, symbol resolution, diagnostic/attempt reads through proof_action
using the observation formats below. context_entry_id is the stable entry ID of an accepted
or original contract declaration; new unsaved/unaccepted helpers have no accepted retrieval context.
Ordinary proof failure should lead to editing or retrieval. A fixed spec may also be false
or unresolved under the current search. Use report_unresolved for a precise unresolved
issue, or check_refutation for an independently checked negative result. Neither seals
the theory or makes its unfinished contracts available as premises.
'''


REVIEW_WAIT_INSTRUCTIONS = '''
read_theory includes planning_review obligations. Before finish or report_unresolved,
record_review_decision for each pending assigned issue: issue_id, decision (import,
local, retain), reason, entry_ids and concrete remaining obligations. Import decisions
require accepted imports. A local decision allocates proof work; it does not establish it.
If selected generated providers are not yet exported, use proof_action with
{"action":"wait_for_providers","providers":["provider theory"],"entry_ids":["target ID"],
"reason":"exact interface needed","review_issue_ids":["matching issue ID"]}.
Only the named entries wait; continue other runnable contracts in this theory.
Release the worker only when no runnable pending contract remains. Ready entries
resume after their providers publish certified exports. This preserves proofs and
costs and adds no imports. Do not report_unresolved
merely to wait for an unsealed provider. Waiting edges must remain acyclic. On resume,
check provider premises, select imports or a local alternative, and update review decisions.
'''
ASYNC_INSTRUCTIONS = """
ASYNCHRONOUS DOCUMENT CHECKS:
check_theory/check_sketch submit an immutable snapshot and return task_id promptly.
Use get_check_result for an immediate snapshot, or wait_checks when no independent work remains.
Foreground replies can include completed_checks for previously submitted snapshots.
Each notice identifies a durable receipt; full diagnostics remain available by task_id.
In document mode wait_checks waits for at least one terminal task or session interruption;
its legacy timeout field is not a polling deadline. Task timeouts and experiment budget remain active.
Keep one native check in flight. While it runs, read or edit proof bodies of other
unreserved entries and use static premise queries. Checked entries, accepted proofs,
imports, declarations and sketch metadata are reserved until the result is terminal.
Use entry_ids to select a focused batch and leave other targets available to edit.
Do not busy-poll. Completion validates the snapshot, not subsequent draft edits.
Before finish or ending the session, consume all pending task results. A task ID is
not GREEN. Native queries sharing the prover require waiting; static queries do not.
Ordinary helpers can be proved directly; use sketch only for conditional decomposition.
If finish reports publication_deferred, this session ends with proofs/draft preserved.
Publication failures do not dispose contracts or justify rewriting accepted proofs.
"""
DOCUMENT_INSTRUCTIONS += ASYNC_INSTRUCTIONS

INSTRUCTIONS += '\n' + ADVICE_INSTRUCTIONS + REVIEW_WAIT_INSTRUCTIONS
DOCUMENT_INSTRUCTIONS += '\n' + ADVICE_INSTRUCTIONS + REVIEW_WAIT_INSTRUCTIONS

# Compatibility exports for callers and frozen transcript tooling.
from regen.planning.generation_policy import (
    GENERATION_STRATEGIES, generation_strategy, policy_for, resolve_strategy,
)


def _reclaim_completed_heaps(root, result):
    """Only call after future.result(): the controller's finally has completed."""
    if exports_available(result.get('status')) and result.get('provider', {}).get('status') == 'completed':
        from regen.infrastructure.resource_budget import reclaim_theory_heaps
        result['heap_reclamation'] = reclaim_theory_heaps(root, result['theory'])


def _progress_marker(controller, state):
    marker = (digest(state.get('proofs', {})), getattr(controller, '_proof_work_version', 0))
    if contract_dispositions_enabled(controller.run):
        marker += (digest({key:value['receipt']['event_id'] for key,value in
                           current_dispositions(controller).items()}),)
    return marker


def _continuation_prompt(theory, state, *, contract_view=None):
    if contract_view is not None:
        if proof_or_refutation_enabled(contract_view):
            return (f'Continue the assigned theory {theory} in the same workspace. '
                    'Ordinary proof failures and candidate timeouts leave targets pending. '
                    'Read the latest native failure, repair the proof, retrieve legal facts '
                    'or revise a helper route; you may also attempt another pending contract. '
                    'Only complete checked positive or negative proofs establish outcomes. '
                    'If no pending contracts remain, finish to publish checked positive facts. '
                    'Preserve refuted declarations as oops; they provide no positive premise. '
                    'A final message is not completion. Existing budgets, drafts, proofs and '
                    'failure history are unchanged. Current target view:\n'
                    +json.dumps(contract_view, ensure_ascii=False))
        return (f'Continue the assigned theory {theory}. Contract dispositions stop only their '
                'own goals and supply no positive facts. Leave these goals as oops, preserve '
                'their fixed declarations, and attempt another pending contract. If no pending '
                'contracts remain, finish to build and publish only checked positive facts; '
                'do not retry disposed contracts or claim the entire theory was proved. '
                'Existing budgets and accepted proofs are unchanged. Current disposition view:\n'
                +json.dumps(contract_view, ensure_ascii=False))
    open_count = len(state['graph']['nodes']) - len(state['proofs'])
    return (f'Continue the same assigned theory {theory}. The previous model turn ended, '
            f'but checker authority still reports status={state["status"]!r} with '
            f'{open_count} open declarations. A final message is not completion. '
            'Use the current draft and latest feedback to keep editing and '
            'checking, or use proof_action report_unresolved/check_refutation when the fixed '
            'goals cannot presently be completed. A model claim alone does not establish falsity. '
            'Do not repeatedly reread unchanged state or wait for another agent to edit this theory; '
            'you own its generation. Repeated reads and sleep are not progress.')


def run_theory_session(root, theory, *, resources, executor, settings, directory,
                       model=None, call_timeout=600, check_timeout=900, candidate_timeout=300,
                       codex_home=None, cancel_event=None, document_mode=True,
                       generation_strategy_name='baseline', focus_contract_id=None,
                       stop_at_focus_contract=False, and_or_control=None, retry_context=None,
                       http_retry_mode=False, effective_budget=False,
                       feedback_retry_mode=True, retry_failed_request_id=None,
                       switchable_theories=None, no_progress_turn_limit=3, retry_unresolved=False, normal_runtime_seconds=None, publication_manager=None):
    from regen.infrastructure.codex_workspace_session import CodexWorkspaceSession
    from regen.infrastructure.workspace_transcript import audit_workspace_session
    from regen.planning.batch_file_planner import INSTRUCTIONS as FORMATS
    if type(no_progress_turn_limit) is not int or not 1 <= no_progress_turn_limit <= 100:
        raise ValueError('no_progress_turn_limit must be an integer from 1 to 100')
    if type(retry_unresolved) is not bool:
        raise ValueError('retry_unresolved must be boolean')
    strategy = generation_strategy(generation_strategy_name)
    controller_class = TheoryController
    controller_options = {}
    if and_or_control is not None:
        from regen.planning.and_or_file_planner_supervisor import \
            AndOrTheoryController
        controller_class = AndOrTheoryController
        controller_options = {
            'and_or_problem': and_or_control['problem'],
            'and_or_state': and_or_control['state'],
            'execution_identity': and_or_control['execution_identity'],
            'arm_attestation_path': and_or_control.get(
                'arm_attestation_path'),
            'supervisor_directory': and_or_control.get(
                'supervisor_directory'),
        }
    controller = controller_class(root,theory,resources=resources,executor=executor,document_mode=document_mode,
        generation_strategy_name=generation_strategy_name, focus_contract_id=focus_contract_id,
        stop_at_focus_contract=stop_at_focus_contract,
        model=model,call_timeout=call_timeout,check_timeout=check_timeout,
        candidate_timeout=candidate_timeout, **controller_options)
    controller.publication_manager = publication_manager
    controller.switchable_theories = list(switchable_theories or [theory])
    try:
        from regen.execution.checker_policy import validate_outcome_upgrade_readiness
        validate_outcome_upgrade_readiness(controller.run, root)
        contract_mode = contract_dispositions_enabled(controller.run)
        from regen.planning.unresolved_evidence import strict_policy_enabled, INSTRUCTIONS as EVIDENCE_INSTRUCTIONS
        evidence_mode = strict_policy_enabled(controller.run)
        proof_only_mode = proof_or_refutation_enabled(controller.run)
        from regen.planning.document_interface import proof_outcome_instructions
        outcome_instructions = proof_outcome_instructions(controller.run)
        if contract_mode and not document_mode:
            raise ValueError('contract-dispositions-v1 requires the document File Planner interface')
        if contract_mode and retry_unresolved:
            raise ValueError('retry_unresolved requires an explicit contract retry event; unsupported under contract-dispositions-v1')
        with event_scope(directory,run_id=controller.run['run_id'],theory=theory):
            durable(directory/'policy.json',{'theory':theory,**controller.options,
                    'generation_strategy':strategy,
                    'focus_contract_id':focus_contract_id,
                    'stop_at_focus_contract':stop_at_focus_contract,
                    'http_retry_mode':http_retry_mode,
                    'feedback_retry_mode':feedback_retry_mode,
                    'retry_failed_request_id':retry_failed_request_id,
                    'retry_unresolved':retry_unresolved,
                    **resources.policy,'mode':'parallel-file-planner-v1','theory_tool_execution':'snapshot-async-v1',
                    'progress_policy':{'no_progress_turn_limit':no_progress_turn_limit,
                        'no_progress_authority':'accepted-proof-or-new-native-candidate-v1',
                        'local_stop_preserves_global_budget':True,
                        'repeated_result_limit':None if effective_budget else 8,
                        'no_information_timeout_seconds':None if effective_budget else call_timeout,
                        'policy':'bounded-final-turns-v1',
                        'information_guard_policy':'disabled-global-time-budget-v1' if effective_budget else 'information-progress-v1',
                        'callback_time_excluded':True,
                        'sleep_policy_version':2,'sleep_item_max_ms':60000,
                        'sleep_semantics':'protocol-display-only; not proof progress',
                        'deadline_authority':('global effective budget; native/action and transport deadlines remain active'
                            if effective_budget else 'no-information deadline and repeated-result limit; native/action deadlines govern callbacks')},
                    'file_planner_interface':'document' if document_mode else 'graph'},immutable=True)
            # Direct session callers obey the same durable stop authority as the
            # repository coordinator. A refutation cannot be retried as a positive
            # goal; an UNKNOWN retry must be explicitly selected and recorded.
            from regen.planning.theory_outcomes import current_outcome
            retained = current_outcome(controller, theory)
            if retained and (retained['status'] == 'refuted' or not retry_unresolved):
                _, state = controller._state(theory)
                result = {'theory':theory, 'status':retained['status'],
                          'theory_status':state['status'], 'theory_outcome':retained,
                          'retained_from_prior_invocation':True,
                          'provider':{'status':'not_started_retained_theory_outcome'},
                          'provider_turns':[], 'continuation_turns':0,
                          'audit':{'terminal':False, 'provider_not_started':'retained_theory_outcome'},
                          'task_ids':sorted(controller.task_ids), 'artifact_dir':str(directory)}
                durable(directory/'result.json', result, immutable=True)
                return result
            from regen.planning.provider_waits import current_wait, claim_ready_wait
            waiting = current_wait(controller,theory)
            if waiting and waiting.get('theory_wait', not waiting['ready']):
                result = {'theory':theory,'status':'waiting_for_provider','provider_wait':waiting,
                          'provider':{'status':'not_started_waiting_for_provider'},
                          'task_ids':sorted(controller.task_ids),'artifact_dir':str(directory)}
                durable(directory/'result.json',result,immutable=True)
                return result
            resumed_wait = (claim_ready_wait(controller,theory) if waiting and any(
                item['ready'] or item.get('invalidated')
                for item in waiting.get('waits', [waiting])) else None)
            # Do not install a retained UNKNOWN into the fresh controller on an
            # authorized retry: doing so would latch its mathematical tool gate.
            with clean_codex_home(codex_home, prefix='regen-theory-auth-',
                                 forbidden_roots=(root, directory)) as auth_home:
                home = auth_home.home
                formats = FORMATS.replace('Return one JSON action per call. No shell, arbitrary files or external tools.',
                    'Use the action formats below inside the approved tools; no shell or external tools.')
                formats = formats.split('{"action":"pause"',1)[0]
                if document_mode:
                    from regen.planning.document_interface import observation_instructions
                    formats = observation_instructions(run=controller.run)
                workspace_view = controller.handle('list_workspace',{'assigned_only':True} if document_mode else {}, {})
                instructions = DOCUMENT_INSTRUCTIONS if document_mode else INSTRUCTIONS
                if proof_only_mode:
                    instructions = instructions.replace(
                        'or unresolved under the current search. Use report_unresolved for a precise unresolved\n'
                        'issue, or check_refutation for an independently checked negative result. Neither seals\n'
                        'the theory or makes its unfinished contracts available as premises.',
                        'or remain unresolved under the current search. Keep unresolved targets pending and\n'
                        'continue repairing from feedback. Use check_refutation only for an independently\n'
                        'checked negation of the fixed goal; it supplies no positive premise.').replace(
                        'Before finish or report_unresolved,', 'Before finish,').replace(
                        'Do not report_unresolved\nmerely to wait for an unsealed provider.',
                        'Keep the contract pending\nwhile waiting for an unsealed provider.')
                if normal_runtime_seconds is not None:
                    clock_path=Path(root)/'parallel-workspace-policy.json'
                    from regen.infrastructure.incremental_log import read_artifact
                    clock_mode=read_artifact(clock_path).get('budget_mode') if clock_path.exists() else None
                    if clock_mode=='experiment-runtime':
                        from regen.infrastructure.experiment_runtime_budget import budget_instructions
                    else:
                        from regen.infrastructure.normal_runtime_budget import budget_instructions
                    instructions += '\n'+budget_instructions(normal_runtime_seconds)+'\n'
                prompt = instructions+strategy['instructions']+'\n'+formats+'\nASSIGNED THEORY: '+theory+'\n'+json.dumps(workspace_view,ensure_ascii=False)
                if proof_only_mode:
                    prompt += '\n'+outcome_instructions+'\n'
                elif contract_mode:
                    prompt += ('\nCONTRACT DISPOSITION POLICY: contract-dispositions-v1. '
                        'report_unresolved requires explicit entry_ids and stops only those fixed contracts. '
                        'check_refutation stops only its checked entry_id. Continue other pending goals; '
                        'disposed goals supply no theorem and remain oops. When every fixed goal is '
                        'proved or disposed, use finish to publish only the checked positive subset. '
                        'An exported_partial theory is usable by consumers but is not fully proved. '
                        'Do not retry or strengthen/weaken disposed contracts.\n')
                if evidence_mode:
                    prompt += '\n'+EVIDENCE_INSTRUCTIONS+'\n'
                if resumed_wait is not None:
                    prompt += '\nPROVIDER WAIT RESUMED (imports unchanged):\n'+json.dumps(resumed_wait,ensure_ascii=False)
                switch_path = Path(root)/'theories'/Path(theory).name/'document'/'active-target.json'
                if switch_path.exists():
                    prompt += '\nSAVED TARGET SWITCH (read current draft and evidence):\n'+switch_path.read_text()
                previous_switches = [json.loads(p.read_text()) for p in (Path(root)/'theory-switches').glob('*.json')]
                previous_switches = [r for r in previous_switches if r['from_theory'] == theory]
                if previous_switches:
                    prompt += '\nPREVIOUS THEORY YIELD (pending work, not a failure disposition):\n'+json.dumps(
                        max(previous_switches,key=lambda r:r['time_unix']),ensure_ascii=False)
                if retry_context is not None:
                    prompt += '\nRECOVERY RECEIPT (not mathematical advice):\n'+json.dumps(retry_context,ensure_ascii=False)
                if focus_contract_id is not None:
                    prompt += ('\nFOCUS FIXED CONTRACT ID: '+focus_contract_id+
                        '\nPrioritize this fixed contract and its supporting helpers. '
                        'All ordinary proof, legal-fact and checker-acceptance rules remain unchanged.')
                providers = []
                transport_anomaly = None
                session_stop_reason = None
                target_completed = controller.target_contract_green()
                if not target_completed:
                    with CodexWorkspaceSession(tools=tools(document_mode),codex_bin=settings['codex_bin'],codex_home=home,
                                               allow_external_call=True,progress_timeout=0 if effective_budget else call_timeout,
                                               http_retry_mode=http_retry_mode,
                                               feedback_retry_mode=feedback_retry_mode,
                                               retry_failed_request_id=retry_failed_request_id) as session:
                        auth_home.require_stopped(lambda: session._closed is True)
                        next_prompt = prompt
                        no_progress_turns = 0
                        idle_targets = set()
                        _, progress_state = controller._state(theory)
                        progress_marker = _progress_marker(controller, progress_state)
                        while True:
                            try:
                                provider = session.run(next_prompt,controller.handle,artifact_dir=directory,model=controller.model,
                                                       reasoning_effort=settings['reasoning_effort'],timeout=call_timeout,
                                                       cancel_event=cancel_event,
                                                       on_abort=getattr(controller,'abort_pending',None),
                                                       stop_when=lambda value: (
                                                           'framework_blocked' if isinstance(value,dict) and value.get('framework_blocked')
                                                           else 'publication_handoff' if isinstance(value,dict) and value.get('publication_handoff')
                                                           else 'publication_deferred' if isinstance(value,dict) and value.get('publication_deferred')
                                                           else 'theory_yielded' if isinstance(value,dict) and value.get('theory_yield')
                                                           else 'waiting_for_provider' if isinstance(value,dict) and value.get('theory_wait')
                                                           else 'theory_outcome' if isinstance(value,dict) and value.get('theory_stop')
                                                           else 'target_contract_green' if stop_at_focus_contract and isinstance(value,dict)
                                                           and value.get('target_contract_green') else None))
                            except BaseException as error:
                                # The proof journal is the authority even if
                                # transport fails after the accepting callback.
                                # A global runtime-integrity fault must still
                                # stop peers even if this target just became GREEN.
                                if isinstance(error, CodexRuntimeError) or not controller.target_contract_green():
                                    raise
                                transport_anomaly = {
                                    'error_type':type(error).__name__,
                                    'diagnostic':str(error)}
                                provider = {
                                    'status':'target_green_post_acceptance_transport_anomaly',
                                    'post_acceptance_transport_anomaly':transport_anomaly}
                            providers.append(provider)
                            _, state = controller._state(theory)
                            target_completed = controller.target_contract_green()
                            if getattr(controller, 'publication_deferred', None):
                                session_stop_reason = 'publication_check_failed'
                                break
                            if getattr(controller, 'managed_publication', None):
                                break
                            if (target_completed or theory_finished(state['status'])
                                    or getattr(controller, 'theory_outcome', None)
                                    or getattr(controller, 'provider_wait', None)
                                    or getattr(controller, 'theory_switch', None)):
                                break
                            if (getattr(controller,'framework_blocked',False)
                                    or state.get('batch_feedback', {}).get('framework_blocked')):
                                blocked_feedback = {**state.get('batch_feedback', {}),
                                                    **getattr(controller, '_framework_failure', {})}
                                emit_event('generation_framework_blocked', theory=theory,
                                           failure_scope=blocked_feedback.get('failure_scope', 'trusted_audit_target'),
                                           native_failure_stage=blocked_feedback.get('native_failure_stage'))
                                break
                            # Idle turns are not mathematical failure evidence.
                            # New runs rotate through pending goals before pausing
                            # the worker; historical policies retain their fallback.
                            marker = _progress_marker(controller, state)
                            if marker != progress_marker:
                                idle_targets.clear()
                            no_progress_turns = no_progress_turns + 1 if marker == progress_marker else 0
                            progress_marker = marker
                            if no_progress_turns >= no_progress_turn_limit:
                                from regen.planning.theory_outcomes import record_unresolved
                                if contract_mode:
                                    from regen.planning.provider_waits import runnable_contract_ids
                                    pending = runnable_contract_ids(controller)
                                    if not pending:
                                        session_stop_reason = 'positive_exports_not_published'
                                        emit_event('contract_exports_unpublished', theory=theory,
                                                   reason='no_progress_with_no_pending_contracts')
                                        break
                                    if evidence_mode or proof_only_mode:
                                        other = next((key for key in pending if key not in idle_targets), None)
                                        if other is None:
                                            session_stop_reason = ('planner_idle_with_pending_contracts'
                                                if proof_only_mode else 'planner_idle_without_outcome_evidence')
                                            emit_event('planner_idle', theory=theory,
                                                reason=session_stop_reason, pending_contract_ids=pending,
                                                completed_turns=no_progress_turns,
                                                positive_proofs_added=0, dispositions_added=0)
                                            break
                                        idle_targets.add(other)
                                        no_progress_turns = 0
                                        next_prompt = _continuation_prompt(theory, state,
                                            contract_view=_contract_view(controller))
                                        next_prompt += ('\nThe previous turn added no native proof work. '
                                            'Try this still-pending contract next: '+other+'. '
                                            'Read its entry and latest failure evidence, revise a candidate '
                                            'or perform a native check. Idle replies do not justify UNKNOWN. '
                                            +(outcome_instructions if proof_only_mode
                                              else EVIDENCE_INSTRUCTIONS))
                                        emit_event('planner_idle_target_selected', theory=theory,
                                            entry_id=other, pending_contract_ids=pending)
                                        continue
                                    record_unresolved(controller, reason='no_progress', origin='controller',
                                        entry_ids=[pending[0]], classification='no_progress',
                                        details={'completed_turns_without_proof_work':no_progress_turns,
                                                 'limit':no_progress_turn_limit,
                                                 'target_selection':'first_pending_contract',
                                                 'disposition_basis':'controller_idle_fallback'})
                                    emit_event('contract_unresolved', theory=theory, entry_id=pending[0],
                                               reason='no_progress', completed_turns=no_progress_turns)
                                    no_progress_turns = 0
                                    progress_marker = _progress_marker(controller, state)
                                    next_prompt = _continuation_prompt(theory, state,
                                        contract_view=_contract_view(controller))
                                    continue
                                record_unresolved(controller, reason='no_progress', origin='controller',
                                    classification='no_progress',
                                    details={'completed_turns_without_proof_work':no_progress_turns,
                                             'limit':no_progress_turn_limit})
                                emit_event('theory_unresolved', theory=theory, reason='no_progress',
                                           completed_turns=no_progress_turns)
                                break
                            next_prompt = _continuation_prompt(theory,state,
                                contract_view=_contract_view(controller) if contract_mode else None)
                    if transport_anomaly is None:
                        audit = audit_workspace_session(
                            directory/'session-transcript.jsonl',
                            require_terminal=not target_completed and not getattr(controller,'framework_blocked',False)
                                and not getattr(controller, 'theory_outcome', None)
                                and not getattr(controller, 'provider_wait', None)
                                and not getattr(controller, 'theory_switch', None)
                                and not getattr(controller, 'managed_publication', None)
                                and not state.get('batch_feedback', {}).get('framework_blocked'),
                            require_real=True)
                    else:
                        audit = {
                            'terminal':False,
                            'post_acceptance_transport_anomaly':transport_anomaly}
                else:
                    audit = {
                        'terminal':False,
                        'provider_not_started':'target_already_journal_green'}
            # Only after the provider and its private authentication lease are
            # closed may another model use this slot. Keep the native owner alive.
            if publication_manager is not None and getattr(controller, 'managed_publication', None):
                publication_manager.release_model(theory)
                controller.complete_publication()
                _, published_state = controller._state(theory)
                if not theory_finished(published_state['status']):
                    session_stop_reason = 'publication_check_failed'
            # A model ending a turn never upgrades pending work to success.
            _, state = controller._state(theory)
            target_completed = controller.target_contract_green()
            outcome = getattr(controller, 'theory_outcome', None)
            waiting = getattr(controller,'provider_wait',None)
            status = ('yielded' if getattr(controller, 'theory_switch', None) else 'waiting_for_provider' if waiting else 'target_green_completed'
                      if target_completed else 'unpublished' if session_stop_reason else outcome['status'] if outcome else 'framework_blocked'
                      if getattr(controller,'framework_blocked',False)
                         or state.get('batch_feedback', {}).get('framework_blocked') else state['status'])
            provider = (providers[-1] if providers else
                        {'status':'not_started_target_already_green'})
            result = {'theory':theory,'status':status,
                      'theory_status':state['status'],'provider':provider,
                      'provider_turns':providers,'continuation_turns':len(providers)-1,'audit':audit,
                      'task_ids':sorted(controller.task_ids),'artifact_dir':str(directory)}
            if contract_mode:
                result.update(_contract_view(controller))
            if session_stop_reason:
                result['session_stop_reason'] = session_stop_reason
            if getattr(controller, 'publication_deferred', None):
                result['publication_deferred'] = controller.publication_deferred
            if getattr(controller, 'theory_switch', None):
                result['switch'] = controller.theory_switch
            if waiting:
                result['provider_wait'] = waiting
            if outcome:
                result['theory_outcome'] = outcome
            if target_completed:
                snapshot = controller._runtime()[3].replay_snapshot()
                result['target_authority'] = {
                    'focus_contract_id':focus_contract_id,
                    'journal_commit_id':snapshot['commit_id'],
                    'journal_sequence':len(snapshot['records']),
                    'proof_body_sha256':digest(
                        state['proofs'][focus_contract_id]),
                }
            if transport_anomaly is not None:
                result['post_acceptance_transport_anomaly'] = \
                    transport_anomaly
            durable(directory/'result.json',result,immutable=True)
            return result
    except CodexRuntimeError as error:
        # Cover launcher/final-audit faults outside session.run as well. Stop
        # charging before controller.close can wait for native worker cleanup.
        # The session already reports callback failures at their first boundary.
        if not getattr(error, '_regen_runtime_failure_emitted', False):
            try:
                emit_event('generation_runtime_integrity_failure', theory=theory,
                    error_type=type(error).__name__, reason=str(error))
                error._regen_runtime_failure_emitted = True
            except BaseException as timing_error:
                error.add_note('runtime integrity timing close failed: '+str(timing_error))
        raise
    finally:
        _cleanup_all([controller.close], primary=sys.exc_info()[1])


def _execution_policy(value, selected):
    value = {} if value is None else deepcopy(value)
    if not isinstance(value, dict) or set(value) - {
            'stages', 'session_stall_retries', 'provider_http_retries', 'provider_feedback_retries',
            'no_progress_turn_limit', 'retry_unresolved'}:
        raise ValueError('invalid execution policy keys')
    stages = value.get('stages', [])
    retries = value.get('session_stall_retries', 0)
    if type(retries) is not int or not 0 <= retries <= 3:
        raise ValueError('session_stall_retries must be an integer from 0 to 3')
    if not isinstance(stages, list):
        raise ValueError('stages must be a list')
    seen = set()
    for stage in stages:
        if not isinstance(stage, list) or not stage:
            raise ValueError('each stage must be a nonempty list')
        for theory in stage:
            if not isinstance(theory, str) or theory not in selected or theory in seen:
                raise ValueError('stage contains an unknown or repeated theory')
            seen.add(theory)
    feedback_retries = value.get('provider_feedback_retries', 1)
    if type(feedback_retries) is not int or feedback_retries not in (0, 1):
        raise ValueError('provider_feedback_retries must be 0 or 1')
    no_progress = value.get('no_progress_turn_limit', 3)
    if type(no_progress) is not int or not 1 <= no_progress <= 100:
        raise ValueError('no_progress_turn_limit must be an integer from 1 to 100')
    retry_unresolved = value.get('retry_unresolved', False)
    if type(retry_unresolved) is not bool:
        raise ValueError('retry_unresolved must be boolean')
    out = {'stages':stages, 'session_stall_retries':retries,
           'provider_feedback_retries':feedback_retries, 'no_progress_turn_limit':no_progress,
           'retry_unresolved':retry_unresolved}
    if 'provider_http_retries' in value:
        http_retries = value['provider_http_retries']
        if type(http_retries) is not int or http_retries not in (0, 1):
            raise ValueError('provider_http_retries must be 0 or 1')
        out['provider_http_retries'] = http_retries
    return out


def _stage_eligible(rows, policy, active=()):
    states = {row['theory']:row for row in rows}
    publication_pending = set()
    def include_wait_providers(selected):
        selected=set(selected); todo=list(selected)
        while todo:
            name=todo.pop(); row=states.get(name,{})
            wait=row.get('provider_wait',{})
            dependencies=[p['theory'] for p in wait.get('providers',[])]
            if name not in selected:
                selected.add(name)
            if wait or name not in original:
                dependencies += [p['theory'] if isinstance(p,dict) else p
                                 for p in row.get('required_imports',[])]
            for provider in dependencies:
                if provider in states and provider not in selected:
                    selected.add(provider); todo.append(provider)
        return selected
    original=set()

    def finished(theory):
        row = states.get(theory, {})
        return (theory_finished(row.get('status'))
                or (row.get('pending_contract_ids') == [] and bool(row.get('contract_dispositions'))))
    for stage in policy['stages']:
        if any(not finished(theory) or theory in active for theory in stage):
            original=set(stage) | publication_pending
            return include_wait_providers(original)
        # A stopped contract scope can release independent later work before its
        # positive exports are published. Keep that publication runnable on a
        # later invocation too: the coordinator's per-invocation failures exclude
        # a worker that already returned unpublished, without permanently
        # stranding consumers behind an unexported earlier stage.
        publication_pending.update(theory for theory in stage
            if not theory_finished(states.get(theory, {}).get('status')))
    return {row['theory'] for row in rows if row['selected']}


def _retry_stalled(error, attempt, retries):
    from regen.infrastructure.codex_workspace_session import SessionStalled, ProviderOverloaded
    # A cleanup failure may leave a live owner; never overlap it with a retry.
    return (isinstance(error, (SessionStalled, ProviderOverloaded)) and attempt <= retries
            and not getattr(error, '__notes__', ()))


FEEDBACK_RETRY_POLICY = 'provider-feedback-retry-v1'


def _native_recovery_state(rows, theory):
    """One durable replacement until an actual native response is received."""
    state = {'incident_id':None, 'started':False, 'seen':set(), 'receipt':None, 'stopped':None}
    for row in rows:
        data, kind = row['data'], row['kind']
        if data.get('theory') != theory:
            continue
        if kind == 'native_recovery_scheduled':
            identity = data['incident_id']
            state['seen'].add(identity)
            state.update(incident_id=identity, started=False, receipt=data['receipt'])
        elif kind == 'native_recovery_stopped':
            state['stopped'] = data['reason']
        elif data.get('incident_id') == state['incident_id'] and state['incident_id']:
            if kind == 'native_recovery_started':
                state['started'] = True
            elif kind == 'native_recovery_session_returned':
                # A clean yield/wait is not a lost owner. Continue the same
                # replacement later, without granting another failure retry.
                state['started'] = False
            elif kind == 'native_recovery_succeeded':
                state.update(incident_id=None, started=False, receipt=None)
    return state


def _feedback_recovery_state(rows, theory):
    """One durable replacement per incident; only its bound response resets it.

    A reserved but unstarted replacement can survive a coordinator restart. Once
    started, a missing success/failure receipt is an uncertain attempt, never an
    extra retry allowance. Completed tools and proof commits are not replayed.
    """
    from regen.infrastructure.effective_time_budget import CHECKPOINT_KIND
    from regen.infrastructure.provider_request_accounting import POLICY as CREDIT_POLICY
    state = {'retries':0, 'failed_request_id':None, 'started':False, 'stopped':None}
    exhausted_request = None
    for row in rows:
        data = row['data']
        kind = row['kind']
        # A new operator-authorized session is distinct from an automatic retry.
        # Bind it to the failed replacement (not its predecessor). Never credit
        # that failure or repeat its pending RPC. The budget records this token.
        if (kind == 'time_budget_started' and exhausted_request
                and data.get('authorization') == 'resume-provider-feedback:' + exhausted_request):
            state = {'retries':0, 'failed_request_id':None, 'started':False, 'stopped':None}
            exhausted_request = None
            continue
        if (kind == CHECKPOINT_KIND
                and data.get('boundary') == 'provider_request_retry_credit'):
            # Credit and adjusted counters are atomic; its derived success
            # event may be absent after a crash between the two publications.
            correction = data.get('correction', {})
            if correction.get('policy') != CREDIT_POLICY:
                continue
            data = correction
            kind = 'provider_feedback_retry_succeeded'
        if data.get('theory') != theory:
            continue
        if kind == 'provider_feedback_retry_succeeded':
            if (state['failed_request_id'] is not None
                    and data.get('failed_request_id') == state['failed_request_id']):
                state = {'retries':0, 'failed_request_id':None,
                         'started':False, 'stopped':None}
        elif data.get('retry_policy') == FEEDBACK_RETRY_POLICY:
            if kind == 'provider_feedback_retry_scheduled':
                state.update(retries=state['retries']+1,
                    failed_request_id=data['failed_request_id'], started=False, stopped=None)
            elif (kind == 'provider_feedback_retry_started'
                  and data.get('failed_request_id') == state['failed_request_id']):
                state['started'] = True
            elif kind == 'provider_feedback_retry_stopped':
                state['stopped'] = data['reason']
                exhausted_request = (data.get('failed_request_id')
                                     if data['reason'] == 'provider_feedback_retry_exhausted' else None)
    return state


def _run_budgeted_theory_session(bridge, *args, **kwargs):
    native_incident = kwargs.pop('native_retry_incident', None)
    with bridge.worker(args[1]):
        if getattr(bridge.stage,'normal_runtime',False) is True:
            kwargs['normal_runtime_seconds'] = bridge.stage.seconds
        if native_incident is None:
            return run_theory_session(*args, effective_budget=True, **kwargs)
        answered = False
        requests = {}
        def observe(event, fields):
            nonlocal answered
            declared = fields.get('theory')
            if declared is not None and declared != args[1] and event.startswith((
                    'generation_', 'theory_generation_', 'model_work_')):
                bridge.stage.cancel('effective_clock_theory_mismatch')
                raise ValueError('native recovery event escaped its assigned theory')
            bridge.handle(event, {**fields, 'theory':args[1]})
            if (not answered and event == 'native_request_started'
                    and fields.get('binding', {}).get('action') in {'check','cold-candidate'}):
                requests[fields['request_id']] = fields['binding']
            if (not answered and event == 'native_request_finished'
                    and fields.get('outcome') in {'completed','timeout'}
                    and fields.get('request_id') in requests):
                bridge.stage.ledger.append('native_recovery_succeeded', theory=args[1],
                    incident_id=native_incident, native_request_id=fields['request_id'],
                    native_binding=requests[fields['request_id']],
                    outcome=fields['outcome'], accepted_state_preserved=True)
                answered = True
                requests.clear()
        with observe_events(observe, publication_guard=bridge.acceptance):
            result = run_theory_session(*args, effective_budget=True, **kwargs)
        if not answered:
            bridge.stage.ledger.append('native_recovery_session_returned', theory=args[1],
                incident_id=native_incident, status=result.get('status'),
                cleanup_confirmed=True, accepted_state_preserved=True)
        return result


def _pause_budget_for_exit(budget, error=None):
    if budget is not None and not budget.finished:
        reason = ('operator_pause' if isinstance(error, (KeyboardInterrupt, SystemExit))
                  else 'infrastructure_error' if error is not None else 'runner_paused')
        # Settle while the gate is still open. Setting event directly first loses
        # the known generation interval since the last monotonic observation.
        budget.cancel(budget.reason or reason)


def _attach_budget_pause(error, budget, active=()):
    if budget is None or budget.finished or not budget.event.is_set():
        return
    error.regen_pause_result = {
        'status':'paused', 'disposition':'pause',
        'reason':budget.reason or 'runner_paused',
        'error_type':type(error).__name__, 'diagnostic':str(error),
        'generation_budget':budget.snapshot(), 'active_theories':list(active),
        'repository_verified':False, 'resume_requires_authorization':True}


def run_parallel_workspace(run_dir, *, theories=None, max_parallel_theories=1, native_slots=1,
                           native_threads=4, resident_limit=1, model=None, call_timeout=600,
                           check_timeout=900, candidate_timeout=300, allow_external_call=False,
                           codex_home=None, integrate=True, file_planner_interface='document',
                           execution_policy=None, native_cpus=4, native_memory_mb=16384,
                           native_pids_limit=1024, provider_build_timeout=1800,
                           build_ml_heap_mb=None, generation_strategy_name=None, focus_contract_id=None,
                           effective_seconds=172800, resume_authorization=None,
                           extend_effective_seconds=None, planning_budget=None, wall_seconds=None, budget_mode=None, budget_seconds=None):
    if budget_mode is None:
        from regen.infrastructure.incremental_log import read_artifact
        from regen.infrastructure.experiment_runtime_budget import MODE, DEFAULT_SECONDS
        frozen_path=Path(run_dir)/'parallel-workspace-policy.json'
        frozen=read_artifact(frozen_path) if frozen_path.exists() else None
        budget_mode=frozen.get('budget_mode','effective-time') if frozen else MODE
        if budget_mode==MODE and budget_seconds is None:
            budget_seconds=frozen['budget_seconds'] if frozen else DEFAULT_SECONDS
    if budget_mode in {'normal-runtime','experiment-runtime'}:
        if type(budget_seconds) not in (int,float) or not math.isfinite(budget_seconds) or budget_seconds<=0:
            raise ValueError('normal-runtime requires explicit positive --budget-seconds')
        if wall_seconds is not None or extend_effective_seconds is not None:
            raise ValueError('normal-runtime cannot use a fixed wall cutoff or legacy budget extension')
        effective_seconds=budget_seconds
    elif budget_mode != 'effective-time':raise ValueError('unsupported parallel budget mode')
    from regen.execution.proof_session_runner import acquire_run_mutation_lock, release_run_mutation_lock
    from regen.infrastructure.audited_llm import model_settings
    if not allow_external_call:
        raise PermissionError('parallel workspace requires --allow-external-call')
    if type(max_parallel_theories) is not int or max_parallel_theories < 1:
        raise ValueError('max_parallel_theories must be positive')
    if file_planner_interface not in {'document','graph'}:
        raise ValueError('file_planner_interface must be document or graph')
    root = Path(run_dir).resolve()
    generation_strategy_name = resolve_strategy(root, generation_strategy_name)
    strategy = generation_strategy(generation_strategy_name)
    # This is the sole coordinator/legacy-runner exclusion lock. Worker actions do
    # not acquire it; their mutations are theory-owned and short journal transactions.
    resources = NativeResources(native_slots,native_threads,resident_limit,
        cpus=native_cpus,memory_mb=native_memory_mb,pids_limit=native_pids_limit,
        provider_build_timeout=provider_build_timeout,build_ml_heap_mb=build_ml_heap_mb)
    lock = acquire_run_mutation_lock(root,operation='parallel-workspace')
    executor = None
    budget = bridge = None
    old_signals = {}
    terminating = False
    if threading.current_thread() is threading.main_thread():
        def terminate(signum, frame):
            nonlocal terminating
            # The service manager bounds shutdown; repeated soft signals must
            # not interrupt cancellation halfway through resource cleanup.
            if terminating:
                return
            terminating = True
            raise KeyboardInterrupt('parallel workspace terminated by signal '+str(signum))
        for signum in (signal.SIGTERM, signal.SIGHUP):
            old_signals[signum] = signal.signal(signum, terminate)
    try:
        # Publish before controller/context recovery can emit native events.
        # This is a schema marker, not the start of effective generation.
        emit_event('parallel_generation_clock_started', clock_schema='theory_effective_v1',
                   run_dir=str(root))
        overview = WorkspaceController(root,theories=theories,model=model,
            call_timeout=call_timeout,check_timeout=check_timeout,candidate_timeout=candidate_timeout)
        from regen.execution.checker_policy import validate_outcome_upgrade_readiness
        validate_outcome_upgrade_readiness(overview.run, root)
        overview.document_mode = file_planner_interface == 'document'
        selected = overview.selected
        policy = _execution_policy(execution_policy, selected)
        if contract_dispositions_enabled(overview.run) and file_planner_interface != 'document':
            raise ValueError('contract-dispositions-v1 requires the document File Planner interface')
        if contract_dispositions_enabled(overview.run) and policy['retry_unresolved']:
            raise ValueError('retry_unresolved requires an explicit contract retry event; unsupported under contract-dispositions-v1')
        if overview.run.get("execution_input_kind") != "refine-dataset":
            raise ValueError("parallel workspace requires isolated refine-dataset input; legacy shared build directories are unsupported")
        if overview.run.get('execution_input_kind')=='refine-dataset':
            from regen.preparation.checker_context import load_context
            context = load_context(Path(overview.run['checker_context_root']))
            if context['checker_context_id'] != overview.run['checker_context_id']:
                raise ValueError('checker context differs from frozen run')
        settings = runtime_verified_settings(model_settings())
        workspace_policy = {'mode':'parallel-file-planner-v1',
            'generation_strategy':strategy,
            'document_check_policy':'independent-document-entries-v1',
            'focus_contract_id':focus_contract_id,
            'selected_theories':selected,'max_parallel_theories':max_parallel_theories,
            'theory_tool_execution':'snapshot-async-v1','file_planner_interface':file_planner_interface,
            **resources.policy,**overview.options,'integration_required':integrate,
            'execution_policy':policy}
        if budget_mode in {'normal-runtime','experiment-runtime'}:
            workspace_policy.update(budget_mode=budget_mode,budget_seconds=budget_seconds)
        if wall_seconds is not None:
            workspace_policy['generation_wall_seconds'] = wall_seconds
        from regen.proofmason.parallel_generation_budget import initialize_parallel_budget
        rows = overview.list_workspace()['theories']
        rows_observed_at = GenerationMonitor.now()
        budget, bridge = initialize_parallel_budget(root, overview, workspace_policy,
            seconds=effective_seconds, resume_authorization=resume_authorization,
            extension_seconds=extend_effective_seconds, rows=rows,
            planning_budget=planning_budget, wall_seconds=wall_seconds,clock_mode=budget_mode)
        budget.ledger.append('parallel_budget_invocation',
            service_invocation_id=os.environ.get('INVOCATION_ID'), pid=os.getpid())
        durable(root/'parallel-workspace-policy.json', workspace_policy, immutable=True)
        executor = CheckExecutor(root/'check-tasks',workers=max_parallel_theories)
        from regen.proofmason.publication_manager import PublicationManager
        publications = PublicationManager(root)
        results, active, failures = [], {}, {}
        from regen.planning.theory_outcomes import current_outcome
        for row in rows:
            if not row['selected'] or theory_finished(row['status']):
                continue
            outcome = current_outcome(overview, row['theory'])
            if outcome and (outcome['status'] == 'refuted' or not policy['retry_unresolved']):
                failures[row['theory']] = {'reason':'theory_'+outcome['status'],
                    'status':outcome['status'], 'outcome':outcome, 'retained_from_prior_invocation':True}
        attempts, directories = {}, {}
        stall_attempts = {}
        from regen.infrastructure.provider_http_failure import recovery_streak, recovery_decision
        retry_not_before = {}
        rotation_order = list(selected)
        for switch in sorted((root/'theory-switches').glob('*.json'),
                             key=lambda p: json.loads(p.read_text())['time_unix']):
            receipt = json.loads(switch.read_text())
            for name, front in [(receipt['from_theory'],False),(receipt['to_theory'],True)]:
                if name in rotation_order:
                    rotation_order.remove(name)
                    rotation_order.insert(0 if front else len(rotation_order),name)
        cancel_event = budget.event
        budget.start(abort=cancel_event.set)
        sessions = root/'parallel-sessions'/uuid4().hex
        with event_scope(sessions,run_id=overview.run['run_id'],phase='proof') as monitor, \
                observe_events(bridge.handle, publication_guard=bridge.acceptance):
            # Publication waiters keep their owning sessions alive without using a model slot.
            with ThreadPoolExecutor(max_workers=max(max_parallel_theories,len(selected)),thread_name_prefix='file-planner') as agents:
                try:
                    if monitor is not None:
                        monitor.transition('proof_construction')
                    refresh = False
                    while True:
                        budget.check()
                        if refresh:
                            rows = overview.list_workspace()['theories']
                            rows_observed_at = GenerationMonitor.now()
                        eligible = _stage_eligible(rows, policy, active.values())
                        for row in sorted(rows, key=lambda r: rotation_order.index(r['theory'])
                                          if r['theory'] in rotation_order else len(rotation_order)):
                            if len(publications.generating(active.values()))>=max_parallel_theories:
                                break
                            theory = row['theory']
                            if (theory not in eligible or theory in failures or theory in active.values()
                                    or not row['ready_for_proof_action']
                                    or retry_not_before.get(theory, 0) > monotonic()):
                                continue
                            feedback_state = _feedback_recovery_state(budget.ledger.rows, theory)
                            native_state = _native_recovery_state(budget.ledger.rows, theory)
                            if native_state['started'] or native_state['stopped']:
                                budget.cancel(native_state['stopped'] or 'native_recovery_interrupted')
                                budget.check()
                            if native_state['receipt'] is not None:
                                from regen.execution.check_tasks import RecoverableNativePreparationError
                                retry_error = RecoverableNativePreparationError(
                                    'resume reserved native recovery', **native_state['receipt'])
                                retry_error.read_receipt(root)
                            if feedback_state['stopped'] or feedback_state['started']:
                                # A previous coordinator already spent this replacement.
                                # Do not turn explicit run resume into another request.
                                budget.cancel(feedback_state['stopped'] or 'provider_feedback_retry_interrupted')
                                budget.check()
                            retry_not_before.pop(theory, None)
                            attempt = attempts.get(theory, 0) + 1
                            attempts[theory] = attempt
                            directory = sessions/theory
                            if attempt > 1:
                                directory = directory/f'retry-{attempt-1:03d}'
                            directories[theory] = directory
                            durable(directory/'attempt.json', {'theory':theory,'attempt':attempt,
                                'call_timeout':call_timeout}, immutable=True)
                            context = copy_context()
                            from regen.planning.document_recall import retry_summary
                            if feedback_state['failed_request_id'] is not None:
                                budget.ledger.append('provider_feedback_retry_started', theory=theory,
                                    failed_request_id=feedback_state['failed_request_id'],
                                    retry_policy=FEEDBACK_RETRY_POLICY,
                                    attempt_directory=str(directory), accepted_state_preserved=True)
                            if native_state['incident_id'] is not None:
                                budget.ledger.append('native_recovery_started', theory=theory,
                                    incident_id=native_state['incident_id'],
                                    attempt_directory=str(directory), accepted_state_preserved=True)
                            future = agents.submit(context.run,_run_budgeted_theory_session,bridge,root,theory,
                                resources=resources,executor=executor,settings=settings,directory=directory,
                                publication_manager=publications,
                                generation_strategy_name=generation_strategy_name,
                                focus_contract_id=focus_contract_id,
                                switchable_theories=sorted(set(eligible)-set(failures)),
                                retry_context=retry_summary(results,theory),
                                http_retry_mode=bool(policy.get('provider_http_retries', 0)),
                                feedback_retry_mode=bool(policy['provider_feedback_retries']),
                                no_progress_turn_limit=policy['no_progress_turn_limit'],
                                retry_unresolved=policy['retry_unresolved'],
                                retry_failed_request_id=feedback_state['failed_request_id'],
                                native_retry_incident=native_state['incident_id'],
                                codex_home=codex_home,cancel_event=cancel_event,document_mode=file_planner_interface=='document',**overview.options)
                            active[future] = theory
                        if monitor is not None:
                            monitor.update_workspace(rows,active=active.values(),publishing=publications.theories(),failures=failures,
                                observed_at=rows_observed_at,
                                limits={'max_parallel_theories':max_parallel_theories,
                                        'native_slots':native_slots})
                        if not active:
                            deferred = [retry_not_before[row['theory']] for row in rows
                                if row['theory'] in retry_not_before and row['theory'] in eligible
                                and row['theory'] not in failures and row['ready_for_proof_action']]
                            if deferred:
                                # A provider cooldown belongs to its theory, not
                                # to the coordinator. Only wait when no other
                                # ready work can fill a slot, and keep budget /
                                # cancellation checks responsive while idle.
                                cancel_event.wait(min(1, max(0, min(deferred) - monotonic())))
                                # No live writers can change these rows; avoid
                                # replaying the workspace every idle second.
                                refresh = False
                                continue
                            break
                        done,_ = wait(active,timeout=1,return_when=FIRST_COMPLETED)
                        budget.check()
                        # Full slots need no new scheduling decision. With a
                        # free slot, a still-active writer may have sealed a
                        # provider before returning from its session; continue
                        # polling then so its hard dependants can start.
                        refresh = bool(done) or len(publications.generating(active.values())) < max_parallel_theories
                        for future in done:
                            theory = active.pop(future)
                            publications.joined(theory)
                            try:
                                completed = future.result()
                                # A persisted result.json alone is too early:
                                # run_theory_session must finish controller.close
                                # before removing any worker-mounted heap cache.
                                _reclaim_completed_heaps(root, completed)
                                results.append(completed)
                                if completed.get('status') == 'yielded':
                                    target = completed['switch']['to_theory']
                                    for name, front in [(theory,False),(target,True)]:
                                        if name in rotation_order:
                                            rotation_order.remove(name)
                                            rotation_order.insert(0 if front else len(rotation_order),name)
                                if (not theory_finished(completed.get('status'))
                                        and completed.get('status') not in {'waiting_for_provider','yielded'}):
                                    failures[theory] = {'reason':('framework_blocked' if completed.get('status') == 'framework_blocked'
                                                                  else completed.get('session_stop_reason','positive_exports_not_published') if completed.get('status') == 'unpublished'
                                                                  else 'theory_'+completed['status'] if completed.get('status') in {'unknown','refuted'}
                                                                  else 'session_returned_unsealed'),
                                                        'status':completed.get('status')}
                                    if completed.get('theory_outcome'):
                                        failures[theory]['outcome'] = completed['theory_outcome']
                            except Exception as error:
                                from regen.infrastructure.codex_workspace_session import ProviderHTTPError, ProviderFeedbackError
                                result = {'theory':theory,'status':'infrastructure_error',
                                          'error_type':type(error).__name__,'diagnostic':str(error)}
                                from regen.execution.check_tasks import NativeCleanupError, RecoverableNativePreparationError
                                if isinstance(error, NativeCleanupError):
                                    result.update(attempt=attempts[theory], retry_scheduled=False)
                                    durable(directories[theory]/'failure.json', result, immutable=True)
                                    results.append(result)
                                    budget.cancel('native_cleanup_failed')
                                    raise
                                if isinstance(error, RecoverableNativePreparationError):
                                    receipt = error.read_receipt(root)
                                    recovery = _native_recovery_state(budget.ledger.rows, theory)
                                    reason = ('native_recovery_cleanup_failed' if getattr(error, '__notes__', ())
                                              else 'native_recovery_exhausted' if recovery['incident_id'] is not None
                                              else 'native_recovery_duplicate_incident' if receipt['incident_id'] in recovery['seen']
                                              else None)
                                    result.update(attempt=attempts[theory], retry_scheduled=reason is None,
                                        native_recovery=error.record(), incident_id=receipt['incident_id'])
                                    durable(directories[theory]/'failure.json', result, immutable=True)
                                    results.append(result)
                                    if reason:
                                        budget.ledger.append('native_recovery_stopped', theory=theory,
                                            incident_id=receipt['incident_id'], reason=reason,
                                            accepted_state_preserved=True)
                                        budget.cancel(reason)
                                        raise
                                    budget.ledger.append('native_recovery_scheduled', theory=theory,
                                        incident_id=receipt['incident_id'], receipt=error.record(),
                                        prior_attempt_directory=str(directories[theory]),
                                        accepted_state_preserved=True, candidate_replayed=False)
                                    # Let healthy independent work use the serial slot first.
                                    if theory in rotation_order:
                                        rotation_order.remove(theory)
                                        rotation_order.append(theory)
                                    emit_event('native_recovery_scheduled', theory=theory,
                                        incident_id=receipt['incident_id'], next_attempt=attempts[theory]+1)
                                    continue
                                if isinstance(error, ProviderFeedbackError):
                                    recovery = _feedback_recovery_state(budget.ledger.rows, theory)
                                    if not isinstance(error.failed_request_id, str) or not error.failed_request_id:
                                        budget.cancel('provider_feedback_missing_request_identity')
                                        raise
                                    reason = (
                                        'provider_feedback_cleanup_failed' if getattr(error, '__notes__', ())
                                        else 'provider_feedback_retry_disabled' if not policy['provider_feedback_retries']
                                        else 'provider_feedback_retry_exhausted' if recovery['retries'] >= 1
                                        else None)
                                    result.update(attempt=attempts[theory], retry_scheduled=reason is None,
                                        failed_request_id=error.failed_request_id, failure=error.failure)
                                    durable(directories[theory]/'failure.json', result, immutable=True)
                                    results.append(result)
                                    receipt = dict(theory=theory, failed_request_id=error.failed_request_id,
                                        failure=error.failure, retry_policy=FEEDBACK_RETRY_POLICY,
                                        prior_attempt_directory=str(directories[theory]),
                                        accepted_state_preserved=True, replay_executed_tools=False)
                                    if reason is not None:
                                        budget.ledger.append('provider_feedback_retry_stopped', **receipt,
                                            reason=reason, retries_used=recovery['retries'])
                                        budget.cancel(reason)
                                        raise
                                    # The future has joined its session/controller cleanup.
                                    # Reserve before any replacement can issue provider work.
                                    budget.ledger.append('provider_feedback_retry_scheduled', **receipt,
                                        retry_number=1, next_attempt=attempts[theory]+1)
                                    emit_event('provider_feedback_retry_scheduled', theory=theory,
                                        failed_request_id=error.failed_request_id,
                                        next_attempt=attempts[theory]+1)
                                    continue
                                http_error = isinstance(error, ProviderHTTPError)
                                if not http_error:
                                    stall_attempts[theory] = stall_attempts.get(theory, 0) + 1
                                decision = (recovery_decision(error.failure,
                                    recovery_streak(budget.ledger.rows, theory, error.failure),
                                    enabled=bool(policy.get('provider_http_retries', 0)),
                                    cleanup_failed=bool(getattr(error, '__notes__', ()))) if http_error else {})
                                retry = (decision['retry'] if http_error else
                                         _retry_stalled(error, stall_attempts[theory], policy['session_stall_retries']))
                                result.update(attempt=attempts[theory], retry_scheduled=retry)
                                durable(directories[theory]/'failure.json',result,immutable=True)
                                results.append(result)
                                from regen.execution.check_tasks import ImplementationChangedError
                                if isinstance(error, ImplementationChangedError):
                                    raise  # Global frozen-code drift invalidates every worker.
                                if isinstance(error, CodexRuntimeError):
                                    # Session events normally close the clock at
                                    # detection. This also covers bootstrap/audit
                                    # failures outside session.run; never consume
                                    # HTTP allowance or keep healthy peers running
                                    # against the same broken trust boundary.
                                    budget.cancel('runtime_integrity_failure')
                                    raise
                                if retry:
                                    if http_error:
                                        # This point is reached only after session/controller close.
                                        # Reserve durably before scheduling a new provider request.
                                        used = decision['consecutive_failures']
                                        delay = decision['delay_seconds']
                                        budget.ledger.append('provider_http_retry_scheduled', theory=theory,
                                            retry_number=used, failure=error.failure,
                                            consecutive_failures=used, retry_policy=decision['retry_policy'],
                                            prior_attempt_directory=str(directories[theory]),
                                            delay_seconds=delay, accepted_state_preserved=True)
                                        retry_not_before[theory] = monotonic() + delay
                                        emit_event('provider_http_retry_scheduled', theory=theory,
                                            retry_number=used, delay_seconds=delay,
                                            next_attempt=attempts[theory]+1)
                                        continue
                                    from regen.infrastructure.codex_workspace_session import ProviderOverloaded
                                    if isinstance(error, ProviderOverloaded):
                                        delay = min(120, 30 * 2 ** min(stall_attempts[theory] - 1, 2))
                                        retry_not_before[theory] = monotonic() + delay
                                        emit_event('provider_overload_backoff', theory=theory,
                                                   delay_seconds=delay, next_attempt=attempts[theory]+1)
                                    emit_event('session_stall_retry_scheduled',theory=theory,
                                               next_attempt=attempts[theory]+1)
                                    continue
                                if http_error:
                                    reason = decision['reason']
                                    budget.ledger.append('provider_http_retry_stopped', theory=theory,
                                        reason=reason, retries_used=recovery_streak(budget.ledger.rows, theory),
                                        failure=error.failure)
                                    budget.cancel(reason)
                                    raise
                                failures[theory] = {'reason':'infrastructure_error',
                                                    'error_type':type(error).__name__,
                                                    'diagnostic':str(error)}
                        # Refill immediately; never wait for an entire wave of theories.
                except BaseException as error:
                    _cleanup_all([lambda: _pause_budget_for_exit(budget, error)], primary=error)
                    # Persistence failure also closes the budget gate. Preserve
                    # the original exception while still stopping every worker.
                    cancel_event.set()
                    budget_paused = budget.event.is_set()
                    _attach_budget_pause(error, budget, active.values())
                    with executor.lock:
                        executor.closed = True
                        pending = list(executor.records)
                    # Cancel before diagnostics: ENOSPC must never leave a
                    # callback running while the agent pool waits to join it.
                    _cleanup_all([
                        *(lambda task=task: executor.cancel(task) for task in pending),
                        lambda: emit_event('parallel_workspace_paused' if budget_paused else 'parallel_workspace_interrupted',
                            exception_type=type(error).__name__,reason=str(error)),
                        lambda: durable(sessions/'interruption.json',{'status':'paused' if budget_paused else 'interrupted',
                            'error_type':type(error).__name__,'diagnostic':str(error),
                            'active_theories':list(active.values()),
                            'generation_budget':budget.snapshot()}),
                        *([lambda: monitor.transition('proof_construction','paused',
                            reason=str(error),active_theories=list(active.values()),
                            generation_budget=budget.snapshot())] if monitor is not None else []),
                    ], primary=error)
                    raise
            final = overview.list_workspace()
            final['worker_count'] = max_parallel_theories
            if monitor is not None:
                monitor.update_workspace(final['theories'],failures=failures,
                    limits={'max_parallel_theories':max_parallel_theories,'native_slots':native_slots})
            incomplete = [row for row in final['theories']
                          if row['selected'] and not theory_finished(row['status'])]
            eligible = _stage_eligible(final['theories'], policy)
            runnable = [row['theory'] for row in incomplete
                        if row['ready_for_proof_action'] and row['theory'] not in failures
                        and row['theory'] in eligible]
            if runnable:
                raise RuntimeError('scheduler exited while runnable theories remain: '+', '.join(runnable))
            blocked = {row['theory']:{'reason':('priority_stage_incomplete'
                       if row['theory'] not in eligible else 'dependency_blocked'),
                       'unsealed_providers':row.get('unsealed_providers',[])}
                       for row in incomplete if row['theory'] not in failures}
            for row in incomplete:
                waiting=row.get('provider_wait')
                if waiting and row['theory'] not in failures:
                    unavailable=waiting['unavailable_providers']
                    blocked[row['theory']]={'reason':'waiting_for_provider',
                        'unsealed_providers':unavailable,'wait_receipt_id':waiting['receipt_id'],
                        'provider_failures':{name:failures[name] for name in unavailable if name in failures},
                        'notice':'No proof success claimed; wait resumes only after certified provider publication.'}
            result = {'status':'partial','workspace':final,'results':results,'repository_verified':False,
                      'integration_required':integrate,'failures':failures,'blocked':blocked,
                      'session_attempts':attempts,'execution_policy':policy,
                      'generation_budget':budget.snapshot()}
            all_sealed = all(row['status']=='sealed' or (row['status']=='retired' and not row['contracts'])
                             for row in final['theories'])
            if integrate and all_sealed:
                from regen.execution.repository_integration import integrate_repository
                marker = CURRENT_RESOURCES.set(resources)
                try:
                    if monitor is not None:
                        monitor.transition('integration')
                    with bridge.integration():
                        result['integration'] = integrate_repository(root,timeout=check_timeout)
                except BaseException as error:
                    if monitor is not None:
                        _cleanup_all([lambda: monitor.transition('integration','failed',
                            error_type=type(error).__name__)], primary=error)
                    raise
                finally:
                    CURRENT_RESOURCES.reset(marker)
                result['repository_verified'] = result['integration']['repository_verified']
                result['status'] = 'repository_verified' if result['repository_verified'] else 'integration_failed'
            elif all(row['status']=='sealed' for row in final['theories'] if row['selected']):
                result['status'] = 'selected_theories_sealed'
            elif all(theory_finished(row['status']) for row in final['theories'] if row['selected']):
                result['status'] = 'selected_theories_exported'
                result['all_selected_exported'] = True
                result['all_selected_contracts_proved'] = False
            if result['repository_verified']:
                budget.finish('repository_verified')
                result['disposition'] = 'complete'
            else:
                budget.cancel(result['status'])
                result['disposition'] = 'pause'
                result['resume_requires_authorization'] = True
            result['generation_budget'] = budget.snapshot()
            durable(sessions/'result.json',result,immutable=True)
            if monitor is not None:
                monitor.transition('repository','completed' if result['repository_verified'] else 'paused',
                    outcome=result['status'],repository_verified=result['repository_verified'],
                    result_path=str(sessions/'result.json'),generation_budget=result['generation_budget'])
            return result
    finally:
        primary = sys.exc_info()[1]
        try:
            _cleanup_all([lambda: _pause_budget_for_exit(budget, primary)]
                         + ([executor.close] if executor is not None else []) + [resources.close]
                         + ([bridge.close] if bridge is not None else [])
                         + ([budget.close] if budget is not None else []),
                         primary=primary)
            if primary is not None:
                _attach_budget_pause(primary, budget)
        except BaseException as cleanup_error:
            _attach_budget_pause(cleanup_error, budget)
            raise
        finally:
            _cleanup_all([
                *(lambda signum=signum, handler=handler: signal.signal(signum, handler)
                  for signum, handler in old_signals.items()),
                # A failed join may leave callbacks able to mutate this run.
                # Keep ownership until they stop or the service exits.
                *([lambda: release_run_mutation_lock(lock)]
                  if executor is None or executor.shutdown_complete else []),
            ], primary=sys.exc_info()[1])
