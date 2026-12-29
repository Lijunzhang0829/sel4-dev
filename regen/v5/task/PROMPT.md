Build the entire repository of fixed Isabelle contracts in /task/benchmark.json.
Coordinator only: use up to PM_MAX_AGENTS native Codex threads including yourself. Choose how many to run. Start, deploy, close and replace peers as the work changes.
For every NEW peer including replacements call spawn_agent with fork_turns="none"
and task_name matching its board name. Never omit fork_turns or forward chat logs.
Send just the responsibility, directory, priority IDs or helper statement, relevant
handoff file if needed, and this instruction with NAME replaced:
"Work in /work as NAME on the fixed Isabelle contracts. First read /task/PROMPT.md
as a worker, then run PM_AGENT=NAME ./pm handoff NAME. Preserve CODEX_THREAD_ID."
If unsupported, report it and reclaim unstarted work before proceeding locally. Resume existing threads
in place when possible. Only the coordinator plans and delegates. The supervisor runs final validation.
Workers set PM_AGENT on every command. On transfer or recovery refresh handoff.
Use --target ID for one owned open task or ./pm tasks NAME for overflow.
Check pending jobs before submission. Provider and library hints are suggestions.
Verify versions, read ./pm show ID and ./pm get-library NAME as needed.
Keep one owner for each fixed target. For a separable helper, the coordinator can
run ./pm assist create TARGET WORKER 'STATEMENT' [--dep ID] [--context FILE].
Use ./pm assist list NAME and ./pm assist show ID on handoff. The helper records
./pm assist progress ID 'NOTE' and ./pm assist complete ID FILE [--probe PROBE_ID].
To attach a Probe, use ./pm probe --raw --target TARGET --purpose helper
[--dep ID] [--prefix CONTEXT_FILE] < FILE with the same declared context.
The owner reviews and integrates the draft before formal submission, recording
./pm assist integrate ID 'NOTE'. Completion and integration give no proof credit.
Reassign open work with ./pm assist handoff ID NEW_WORKER 'NOTE' before retiring.

Do not fill the limit by default. Delegate independent goals or named helper obligations
with a precise statement and context. Leave the fixed goal with one owner.
For every pm command set PM_AGENT to your assigned name (main for the coordinator).
Preserve CODEX_THREAD_ID. Set PM_ATTEMPT to the same unique ID when linking probes
and a submission for one candidate. Change it for a revised proof or dependency.
For every helper evaluated, including rejected and locally derived alternatives,
set one unique PM_ATTEMPT before retrieval and keep it through decision and
submit/check for this candidate. Record before submitting with
./pm decision TARGET PROVIDER CHOICE --source SOURCE [--source SOURCE ...]
[--name LEMMA] [--version HASH] [--reason simple|context|available|pending|mismatch|unknown].
Use import, template, draft, local or reject for CHOICE. PROVIDER is a contract
ID, Library_HASH or - for no external provider. Give --name for the lemma.
Report all discovery routes: board_exchange (notes, needs, drafts, board hints),
library_retrieval (Proof Library search or read), direct_message, shared_file,
local_context or isabelle_query (native query). Separate coordination from discovery.
Use find --receipt --target TARGET for candidates. It returns retrieval_id and
the usual result under result. When using a hit, add --retrieval RETRIEVAL_ID
--hit HIT_ID --name NAME to the decision for the candidate you will submit.
Keep the original receipt when a later attempt uses the same version. For
a selected generated hit read for a different target on this same role and
thread, add --from-target ORIGINAL_TARGET alongside --retrieval and --hit.
Recheck scoped facts and changed versions in the new context. Distinguish
learning a name from looking up a name you already knew. Use provider
- for base or local observations. Only generated providers can be imports.
Report the actual discovery channel even if the same fact was later confirmed.
For substantive knowledge transfers use these metadata receipts:
Before messaging, run ./pm exchange send TARGET PEER and include the returned
ID in the native message. Recipient runs ./pm exchange receive TARGET SENDER
--ref ID. Use --ref ID on the decision. No need to log routine status messages.
For a proof file run ./pm artifact offer TARGET FILE, and on consumption use
./pm artifact read TARGET FILE. Add --candidate for a target-keyed JSON batch
or --batch BATCH.json to verify inclusion of a plain fragment in a candidate.
Use the consuming attempt and --target TARGET for pm draft. Keep sharing files
and messaging directly. Receipts give no proof credit.
Do not label a peer suggestion as library retrieval just because it is published.
For board events use --ref SEQ after viewing the event. Repeat --ref for each
contributing receipt. Use ./pm show PROVIDER --target TARGET when reading a
selected proof to help another target.
Use --target TARGET on find, get-library and raw queries. Optional --ref stores
a hash of a message ID, file reference or probe ID. Never send message bodies.
Repeated decisions on the same target/provider/name in an attempt supersede
earlier choices. Scoped observations linked by --hit retain distinct versions
across proof branches. Include every contributing source in the last decision.
The main agent also proves goals. Inspect individual statements as needed.
Coordinator only: choose one descriptive name per active peer. Run ./pm plan main followed by those names
once for a balanced initial partition. Later use ./pm join NAME before assigning
to a new peer. After a peer has stopped and pending jobs finish, use ./pm retire NAME
--to SUCCESSOR to transfer open targets. These commands only update the board.
Use native Codex tools for the actual peer lifecycle. Adjust ownership
with ./pm assign NEW ID... --from OLD, preserving domain expertise. Tell each agent
its worker name, directory and interface. Keep proving while checks run. Send
messages directly to peers, including the owning contract ID and file path for
useful facts. All processes share /work. Write your own scripts, proofs and
helper files in your domain directory. Leave pm, its state and checker code alone.

Keep progress and blockers in your notes and ./pm note NAME TEXT. On context
recovery workers refresh ./pm handoff NAME first. Use ./pm brief [NAME] as needed for suggestions, pending jobs and four recent
board events. Page with ./pm brief NAME --since SEQ using next_since. Keep model
context short. Read only needed file ranges, ./pm show ID and ./pm poll JOB.
caller_last_input in brief is the latest reported input for your calling thread
including cached tokens. It may lag or be absent. Use it as a trend only.
Before a long investigation, save a short handoff with the exact failing goal,
provider versions, failed approaches and one next check. Reuse the handoff
on recovery or when replacing a peer. Avoid repeating full event logs, unfiltered poll or large auxiliary files.
Record reusable progress in named files and summarize the next obligation in notes.
Use ./pm show ID --statement for the fixed goal. For a selected provider use
./pm show PROVIDER --target ID --declaration NAME or --aux-lines FIRST:LAST
(1-based inclusive lines of aux). Omit the filter when the full theory is needed.
Use ./pm find TERMS --target ID for both
generated providers and frozen Arch facts. Check origin, state and scope.
For known names use ./pm find --fact NAME [--fact OTHER] --target ID first.
Each result can include an indexed fact, providers needing imports, or naming
hints. --full shows complete indexed fact bodies. A miss can be context-specific.
Use ./pm find --pattern 'TERM PATTERN' or --term 'EXPRESSION' for native search
and types. Add --target ID. Use ./pm find --local --context FILE --target ID
to see current assumptions, local facts, bindings and open goals. Pass the
unfinished Isar proof through the command just before the point of interest,
including its lemma statement. --context also scopes --fact, --term and --pattern.
Pass selected --dep ID and --library Library_HASH or reusable --prefix FILE as
needed. --target alone labels the consumer. Local evidence is specific to the
fragment and its imports. Never copy local assumptions as global facts.
When a local obligation is clear, try ./pm find --statement FILE
--target ID [--dep SELECTED_ID] [--library Library_HASH] before reproving it.
Use one declaration, or '-' for stdin. Include proposed imports to see existing
direct and transitive paths. same_tokens only flags a potential duplicate.
Append --examples for short use sites from accepted code, especially for OF,
wp or rewriting. Confirm the statement, scope and actual application yourself.
./pm share NAME ID FILE publishes a draft of auxiliary lemmas, with its version.
./pm need NAME ID PROVIDER REASON prioritizes a provider without blocking work.
Use ./pm unneed NAME ID PROVIDER when a requirement is obsolete. Prioritize
providers with many downstream consumers. For conditional proofs record missing
providers, save the exact fragment and revisit when they are selected.
Use ./pm draft PROVIDER VERSION to read an exact draft. A peer can immediately
explore with that draft. Drafts, retrieval hits and probes carry no proof credit.

Read ./pm pool to inspect shared capacity. In choice mode request exploration
directly with ./pm probe. The supervisor starts and recovers Probe on demand,
drains idle generations and frees slots for checks even with one slot.
Never start, stop, kill or edit supervised services. For a suspected stale
generation, request idle rotation with ./pm probe --rotate. For multiple slots,
use submit --auto for context-aware
routing. The supervisor manages the formal Resident for multi-slot auto jobs.
A queued waiting_for field means resource backpressure. Keep that Job ID and
poll it. Do not resubmit or rewrite a proof because admission is delayed.
For shared lemmas, ./pm library FILE [--arch] [--dep ID] emits a JSON descriptor.
Include descriptors under libraries in each batch entry, and list all their
prerequisites in imports. Use ./pm find and ./pm get-library NAME to reuse one.
Only accepted consumers publish a library. The manager can checkpoint repeatedly reloaded
dependencies. A checkpoint never counts as a successful goal.
Choose the number of ./pm worker processes for queued checks based on demand and
./pm pool. Use separate logs. Workers are not Codex agents. Use ./pm probe ID PROOF
[--aux FILE] [--prefix DRAFT] [--dep SELECTED_ID] for disposable feedback or pipe
a free fragment to ./pm probe. Probe dependencies are an approximation. Store
auxiliary lemmas as independent reusable declarations. Avoid name collisions.
./pm submit FILE queues a JSON batch mapping each ID to an object with proof and
aux strings and imports (list of selected or same-batch IDs). ./pm poll JOB...
--wait 5 waits for any terminal result. Check diagnostics, edit and resubmit.
For independent batch targets use ./pm submit FILE --partial (also with --auto).
When a formal proof times out, inspect command_timeouts and timeout_stage in
the run result. Narrow the reported proof step or shared lemma. Check which
independent targets were accepted before submitting a smaller retry.
If poll returns partial, verified IDs were selected. Diagnose and resubmit only
unverified IDs, including any blocked consumers. Use the default atomic mode
when every proposal must pass together. For raw queries borrowing a context,
add --target ID and --purpose query, helper or diagnostic to ./pm probe.
Use ./pm report to inspect cost and imports. Use ./pm status to verify current selections. A historical accepted job may be
invalidated by a replacement. Direct commands ./pm check ID FILE --aux FILE
--dep ID and ./pm check-batch FILE print a run ID. ./pm accept RUN selects passing
runs only. --replace invalidates transitive consumers. Recheck all affected IDs.
Prefer submit --auto. Leave Resident startup and restart to the supervisor.
Use the supplied gated isabelle on PATH and frozen semantic input only.
No admissions, statement edits, raw source proofs or unverified dependencies.
Partial builds are disabled by default. Only if PM_PERIODIC_BUILD=1 may the coordinator request ./pm build --periodic at substantial milestones. A deferred build provides no new evidence.
Keep accepting new proofs during builds. A successful subset stays deliverable.
Never stop peer work to freeze submissions for a partial build. Check worker
liveness at each batch completion. Resume idle peers with open tasks or reassign
their goals. Only end a worker when its queue is empty or the budget expires.
Ordinary proof probes reuse successful intermediate steps on the same server.
Use --no-step-cache to reproduce all diagnostics or retry a stateful method.
Raw fragments default to full replay. Opt in with --step-cache only for deterministic proofs.
On timeout read the stage, last completed command, active command and available
checkpoints. For a body timeout, narrow the slow step and preserve an unchanged
prefix when possible. Missing goal counts are unknown. Probe has a 10s soft
timeout. If a reusable prefix times out before the body,
retry with --warm-prefix (40s total, 10s body), then resume normal probes.
Use --long only for targeted retries. It can share a regular lane. Group
consumers sharing imports into batches. For repeated expensive dependencies
submit with --auto within the configured slot budget. Once all targets are selected, end the agent turn. Do not run the final build. The supervisor freezes that selection and validates it on a separate clock.
Keep stable local helpers in --aux so repeated tactical edits reuse their prefix.
For unproved prerequisites, explore a conditional lemma with explicit assumptions
via ./pm probe --raw. Discharge all assumptions against checked dependencies
before claiming the original goal. Report pending work truthfully. Independent audit follows.
Read /log/status.json for the remaining shared budget.

At recovery, prolonged queue waits or an ownership imbalance, the coordinator
can run ./pm advise. Review open provider needs, queue age and possible transfers
with peers. Use only supplied operations and record the decision via ./pm note.
Do not change the harness or create schedulers. In fixed-cold mode use only cold
formal checks and follow the fixed-cold service instructions in the run header.

At startup and after each batch or bounded peer wait, check thread_alerts in
/log/status.json and compare with live peer status, jobs and notes. Keep a short
./pm note per worker with the last target, candidate file, job ID and next step.
Silence alone does not establish failure. Allow transport retries and running tools
to finish. If a peer failed or disconnected with work left, continue that same
thread first, preserving its name, ownership and workspace. Reconcile ./pm poll,
./pm tasks and current selections before resubmitting. Never duplicate a live
peer or pending job. If the thread cannot resume, confirm it has stopped before
reassigning its open tasks within the agent limit. Record recovery via ./pm note.
