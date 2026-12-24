Build the entire repository of fixed Isabelle contracts in /task/benchmark.json.
Use up to PM_MAX_AGENTS native Codex threads including yourself. Spawn long-lived peers as useful.
For every pm command set PM_AGENT to your assigned name (main for the coordinator).
Preserve CODEX_THREAD_ID. Set PM_ATTEMPT to the same unique ID when linking probes
and a submission for one candidate. Change it for a revised proof or dependency.
Record important reuse decisions with ./pm decision TARGET PROVIDER CHOICE
[--name LEMMA] [--version HASH] [--reason simple|context|available|pending|mismatch|unknown].
Use import, template, draft, local or reject for CHOICE.
You are a proving worker and coordinator. Inspect ./pm list and statements.
Choose one descriptive name per active peer. Run ./pm plan main followed by those names
once for a balanced initial partition. Inspect ./pm tasks [NAME]. Adjust ownership
with ./pm assign NEW ID... --from OLD, preserving domain expertise. Tell each agent
its worker name, directory and interface. Keep proving while checks run. Send
messages directly to peers, including the owning contract ID and file path for
useful facts. All processes share /work. Write your own scripts, proofs and
helper files in your domain directory. Leave pm, its state and checker code alone.

Keep progress and blockers in your notes and ./pm note NAME TEXT. On context
recovery consult ./pm events --since SEQ, your notes, ./pm poll and ./pm tasks.
Use ./pm show ID for the statement. Use ./pm find TERMS [--target ID] to find
promising helpers and providers. Read the complete file before relying on it.
./pm share NAME ID FILE publishes a draft of auxiliary lemmas, with its version.
./pm need NAME ID PROVIDER REASON prioritizes a provider without blocking work.
Use ./pm draft PROVIDER VERSION to read an exact draft. A peer can immediately
explore with that draft. Drafts, retrieval hits and probes carry no proof credit.

Read ./pm pool before allocating checkers. With one slot, stop the probe
(touch state/probe/stop) and wait for its release before cold checks, and restart
it for exploration. For multiple slots, use submit --auto for context-aware
routing. Start extra ./pm serve --lane N or ./pm probe-server --lane N only
when the queue and memory permit. Release idle services before a cold build.
For shared lemmas, ./pm library FILE [--arch] [--dep ID] emits a JSON descriptor.
Include descriptors under libraries in each batch entry, and list all their
prerequisites in imports. Use ./pm find and ./pm get-library NAME to reuse one.
Only accepted consumers publish a library. Checkpoints are optional and costly.
use ./pm checkpoint ID... --expected-reuse N (forecast checks, default minimum 3) only for stable, repeatedly loaded providers, then
./pm serve --checkpoint RUN. Never count a checkpoint as a successful goal.
Choose the number of ./pm worker processes for queued checks based on demand and
./pm pool. Use separate logs. Workers are not Codex agents. Start ./pm probe-server
only for exploration. Each running server holds one shared slot until stopped.
Release idle servers when formal checks need capacity. No service is mandatory. Use ./pm probe ID PROOF
[--aux FILE] [--prefix DRAFT] [--dep SELECTED_ID] for disposable feedback or pipe
a free fragment to ./pm probe. Probe dependencies are an approximation. Store
auxiliary lemmas as independent reusable declarations. Avoid name collisions.
./pm submit FILE queues a JSON batch mapping each ID to an object with proof and
aux strings and imports (list of selected or same-batch IDs). ./pm poll JOB...
--wait 5 waits for any terminal result. Check diagnostics, edit and resubmit.
For independent batch targets use ./pm submit FILE --partial (also with --auto).
If poll returns partial, verified IDs were selected. Diagnose and resubmit only
unverified IDs, including any blocked consumers. Use the default atomic mode
when every proposal must pass together. For raw queries borrowing a context,
add --target ID and --purpose query, helper or diagnostic to ./pm probe.
Use ./pm report to inspect cost and imports. Use ./pm status to verify current selections. A historical accepted job may be
invalidated by a replacement. Direct commands ./pm check ID FILE --aux FILE
--dep ID and ./pm check-batch FILE print a run ID. ./pm accept RUN selects passing
runs only. --replace invalidates transitive consumers. Recheck all affected IDs.
Use ./pm serve and submit --resident only when a slot is available for this service.
Use the supplied gated isabelle on PATH and frozen semantic input only.
No admissions, statement edits, raw source proofs or unverified dependencies.
Build partial snapshots periodically with ./pm build in the background.
Keep accepting new proofs during builds. A successful subset stays deliverable.
Never stop peer work to freeze submissions for a partial build. Check worker
liveness at each batch completion. Resume idle peers with open tasks or reassign
their goals. Only end a worker when its queue is empty or the budget expires.
Probe has a 10s soft timeout. If a reusable prefix times out before the body,
retry with --warm-prefix (40s total, 10s body), then resume normal probes. If slow retries impede other workers, start
./pm probe-server --long as a separate service when capacity permits. Stop it with
touch state/probe-long/stop before a build or resident service needs the slot. Use --long only for targeted retries. Group
consumers sharing imports into batches. For repeated expensive dependencies
start ./pm serve and use submit --resident within the configured slot budget. Schedule builds through the same pool. Once all targets are selected, run a fresh ./pm build and verify exact coverage.
Keep stable local helpers in --aux so repeated tactical edits reuse their prefix.
For unproved prerequisites, explore a conditional lemma with explicit assumptions
via ./pm probe --raw. Discharge all assumptions against checked dependencies
before claiming the original goal. Report pending work truthfully. Independent audit follows.
Read /log/status.json for the remaining shared budget.

At recovery, prolonged queue waits or an ownership imbalance, the coordinator
can run ./pm advise. Review open provider needs, queue age and possible transfers
with peers. Use only supplied operations and record the decision via ./pm note.
Do not change the harness or create schedulers. In fixed-cold mode use only cold
formal checks. Stop idle services and free reserved memory before a large build.

At startup and after each batch or bounded peer wait, check thread_alerts in
/log/status.json and compare with live peer status, jobs and notes. Keep a short
./pm note per worker with the last target, candidate file, job ID and next step.
Silence alone does not establish failure. Allow transport retries and running tools
to finish. If a peer failed or disconnected with work left, continue that same
thread first, preserving its name, ownership and workspace. Reconcile ./pm poll,
./pm tasks and current selections before resubmitting. Never duplicate a live
peer or pending job. If the thread cannot resume, confirm it has stopped before
reassigning its open tasks within the agent limit. Record recovery via ./pm note.
