Build the entire repository of fixed Isabelle contracts in /task/benchmark.json.
Use the three long-lived native Codex threads (yourself plus two subagents).
You are a proving worker and coordinator. Inspect ./pm list and statements.
Choose descriptive domain names for the two agents. Run ./pm plan main NAME NAME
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

Coordinator starts ./pm probe-server and two ./pm worker processes in the background
with separate logs. Restart stopped services as needed. Use ./pm probe ID PROOF
[--aux FILE] [--prefix DRAFT] [--dep SELECTED_ID] for disposable feedback or pipe
a free fragment to ./pm probe. Probe dependencies are an approximation. Store
auxiliary lemmas as independent reusable declarations. Avoid name collisions.
./pm submit FILE queues a JSON batch mapping each ID to an object with proof and
aux strings and imports (list of selected or same-batch IDs). ./pm poll JOB...
--wait 5 waits for any terminal result. Check diagnostics, edit and resubmit.
Use ./pm report to inspect cost and imports. Use ./pm status to verify current selections. A historical accepted job may be
invalidated by a replacement. Direct commands ./pm check ID FILE --aux FILE
--dep ID and ./pm check-batch FILE print a run ID. ./pm accept RUN selects passing
runs only. --replace invalidates transitive consumers. Recheck all affected IDs.
Use ./pm serve and submit --resident only when a slot is available for this service.
Use the supplied four-slot isabelle on PATH and frozen semantic input only.
No admissions, statement edits, raw source proofs or unverified dependencies.
Build partial snapshots periodically with ./pm build. Reserve time and a slot
for a fresh ./pm build after all contracts are selected. Verify the built snapshot
matches this selection. Report pending work truthfully. Independent audit follows.
Read /log/status.json for the remaining shared budget.
