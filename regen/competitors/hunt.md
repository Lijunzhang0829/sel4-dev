# Agent Hunt-style, independent peers
Use python3 /task/coord.py ACTOR OP ARGS from /work. Read /task/PROMPT.md and /task/method.json.
Only the original main may spawn agents. A child uses its assigned hunter ID.
For example: python3 /task/coord.py h2 lock c0001
Main is h1. Spawn all remaining hunters once as persistent peers, give each its own actor
ID, peer IDs and rules. Then hunt too. No dispatcher or static assignment. Reconcile status
on resume. Use only files/ACTOR/ for your own drafts. Other hunters' drafts are read-only.
Maximize personal earnings and finish all targets early. Prefer high value unblockers.
Use status to see balances, prices, active locks, requests, offers and completed IDs.
Coordinate lanes with peers. Never edit ledger, statements or another agent's locks.

* Optional lock ID costs ceil(price/10), lasts 24 hours, max ten simultaneous locks.
  It reserves the payout, not the right to prove. Anyone can solve. No refunds.
* post ROOT_ID AMOUNT 'lemma unique_name: "proposition"' escrows your credits for
  an auxiliary result. Notify peers. Use offer HELPER_ID 'by ...' with a one-line
  proof. Copy the exact returned lemma line (without JSON quotes) into a candidate's
  --aux file, in a compatible context. Offers are untrusted until checked. Reuse
  selected providers via --dep. You may solve your own request.
* Use ./pm check or check-batch then commit RUN. This invokes Basic acceptance and
  settles each newly selected root once. Helper escrow settles on the first accepted
  aux containing its exact line. The active locker receives payment even when a peer
  proved it. Report blockers to peers and continue until all roots are selected.
