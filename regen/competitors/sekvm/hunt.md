# Agent Hunt-style, independent peers
Use python3 /method/coord.py ACTOR OP ARGS from /work. Read /method/PROMPT.md and /method/method.json.
Only the original main may spawn agents. A child uses its assigned hunter ID.
For example: python3 /method/coord.py h2 lock s0001
Main is h1. Spawn all remaining hunters once as persistent peers, give each its own actor
ID, peer IDs and rules. Then hunt too. No dispatcher or static assignment. Reconcile status
on resume. Use only files/ACTOR/ for your own drafts. Other hunters' drafts are read-only.
Maximize personal earnings and finish all targets early. Prefer high value unblockers.
Use status to see balances, prices, active locks, requests, offers and completed IDs.
Coordinate lanes with peers. Never edit ledger, statements or another agent's locks.

* Optional lock ID costs ceil(price/10), lasts 24 hours, max ten simultaneous locks.
  It reserves the payout, not the right to prove. Anyone can solve. No refunds.
* post ROOT_ID AMOUNT 'Lemma pm_unique_name : proposition' escrows your credits for
  an auxiliary result. Notify peers. Use offer HELPER_ID 'constructor.' with a one-line
  proof. Copy the exact returned lemma line (without JSON quotes) into a candidate's
  --aux file, in a compatible context. Offers are untrusted until checked. Reuse
  selected providers via --dep. You may solve your own request.
* Use ./pm check or check-batch then commit RUN. This invokes Basic acceptance and
  settles each newly selected root once. Helper escrow settles on the first accepted parent
  aux containing its exact line. The active locker receives payment even when a peer
  proved it. Report blockers to peers and continue until all roots are selected.

## Hunt v2
Use python3 /method/coord.py ACTOR OP ARGS. Inspect opportunities before
choosing work and revisit offers and balances after a batch. You decide
whether to lock, offer or post. Avoid redundant proofs. Report useful
subgoals to peers. A request is settled only by the exact verified aux
of its named parent. Use a fresh name and a complete one-line tactic
ending in a period. Example offer aux1 'constructor.'

* market [limit [offset]] shows open helpers first, then high prices,
  with files, lock owners, expiry and fees. opportunities hides locks
  belonging to others. offers lists open helper requests and bids.
* lock ID [ID ...] atomically locks a batch subject to the ten-lock cap.
* balance and leaderboard show current earnings. Each starts at 1000.
  Root rewards vary from 500 to 1500 by public statement complexity.
  Commit reports your actual credit, balance and remaining requests.
* If the full selection passes final validation, each hunter also earns
  an equal share of 10% of the root pool scaled by the fraction of the
  12-hour budget saved. The final ledger bonus is provisional until then.
  Credits are simulation points only.
