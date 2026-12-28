"""Forward-only replay of pm find opportunities in the reuse-001 archive.

python3 -B docs/pm-v5/lemma-assessment/history.py [CAMPAIGN] > history.json

This statistics-only replay never reads the cutoff or work/state/refine/selected.json.
The published versions are reconstructed only when selection_committed is seen.
The later actions are labels and never inputs to the opportunity counts.
"""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path


CAMPAIGN = "proofmason-refine-reuse-a6-auto-8h-20261226-001"
GROUPS = Path(__file__).resolve().parents[1] / "reuse-audit/historical_groups.json"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def version(value, newline=False):
    # The receipt fingerprints JSON. The find index hashes encoded JSON with LF.
    text = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return digest((text + ("\n" if newline else "")).encode())


def publish(root, event, versions, libraries, attached):
    # This specific archive is append-only. Only newly accepted entries are used,
    # never rejected members or unrelated targets from partial submissions.
    require(not event["replaced"] and not event["removed"], "Non-append-only selection")
    run = event["native_run_id"]
    require(len(run) == 32 and set(run) <= set("0123456789abcdef"), "Invalid run ID")
    path = root / "work/state/refine/runs" / run / "manifest.json"
    inputs = json.loads(path.read_bytes())["inputs"]
    for target in event["added"]:
        item = inputs[target]
        require(target not in versions, "Added target already published")
        require(version(item) == event["versions"][target], "Candidate version mismatch")
        versions[target] = version(item, newline=True)
        attached[target] = set()
        for lib in item.get("libraries", []):
            fp = version(lib)
            libraries["Library_" + fp] = fp
            attached[target].add("Library_" + fp)


def continuations(root, events):
    # Post-hoc feasibility only. No suffix is returned to the replay process.
    prior = defaultdict(list)
    ended = {e["probe_id"]: e for e in events if e["event_type"] == "probe_finished"}
    extended, identical = set(), set()
    for e in events:
        if e["event_type"] != "probe_queued":
            continue
        r = e["probe_id"]
        pair = e["thread_id"], e["logical_target"]
        end = ended[r]
        if not prior[pair] and end["status"] != "partial":
            continue
        require(len(r) == 32 and set(r) <= set("0123456789abcdef")
                and e["lane"] in {"probe","probe-long"}, "Unexpected request path")
        raw = (root/"work/state"/e["lane"]/r/"input").read_bytes()
        *parts, body = raw[34:].decode().split(chr(1))
        ctx = chr(raw[33])
        require(raw[:32].decode()==r and version([ctx,parts,body])==e["request_hash"],
                "Invalid Probe request")
        for pid, when, old, prefix in prior[pair]:
            if when < e["utc_ns"] and body.startswith(prefix) and body[len(prefix):].strip():
                extended.add(pid)
                if old == (ctx,parts):
                    identical.add(pid)
        if end["status"] == "partial":
            prior[pair].append((r,end["utc_ns"],(ctx,parts),body))
    return dict(full_body_prefix=len(extended),also_same_context=len(identical))


def scan(root):
    frozen = json.loads(GROUPS.read_bytes())
    benchmark = (root / "task/benchmark.json").read_bytes()
    require(digest(benchmark) == frozen["benchmark_sha256"], "Wrong benchmark")
    names = {r["id"]: r["name"] for r in json.loads(benchmark)["contracts"]}
    timeline = (root / "log/timeline.jsonl").read_bytes()
    events = [json.loads(line) for line in timeline.splitlines()]
    require(all(e["campaign_id"] == CAMPAIGN for e in events), "Wrong campaign")
    require(len({e["event_id"] for e in events}) == len(events), "Duplicate event")
    inversions = sum(a["utc_ns"] > b["utc_ns"] for a, b in zip(events, events[1:]))
    events.sort(key=lambda e: e["utc_ns"])
    require(all(a["utc_ns"] < b["utc_ns"] and a["monotonic_ns"] < b["monotonic_ns"]
                for a, b in zip(events, events[1:])), "Ambiguous timeline order")

    versions, libraries, drafts, attached = {}, {}, {}, {}
    previous_hits, attempt_hits = defaultdict(set), defaultdict(set)
    queued, partials = {}, []
    last, last_local, last_attempt = {}, {}, {}
    partial, partial_attempt, proof, proof_attempt = set(), set(), set(), set()
    queries, hit_types, partial_examples = [], [], []
    # A selected opportunity is keyed by (thread, target, provider, name, version).
    # Attempt-specific keys append the attempt ID. Add exposures on retrieval
    # and snapshot the match when the decision occurs, never retroactively.
    earlier, earlier_attempt = set(), set()
    outcomes, outcomes_attempt = defaultdict(set), defaultdict(set)
    choices, pending, jobs, commits = [], defaultdict(dict), {}, 0
    submissions = set()
    for e in events:
        kind = e["event_type"]
        thread, attempt = e["thread_id"], e["attempt_id"]
        if kind == "selection_committed":
            commits += 1
            publish(root, e, versions, libraries, attached)
            for t in e["added"]:
                for key, strict in jobs[e["job_id"]][t]:
                    provider, ver = key[2], key[4]
                    if e["direct_dependencies"][t].get(provider) == ver:
                        outcomes[key].add("import_then_accepted_direct_edge")
                        if strict:
                            outcomes_attempt[strict].add("import_then_accepted_direct_edge")
        elif kind == "board_share":
            drafts[e["target_ids"][0]] = e["version"]
        elif kind == "probe_queued":
            # Reverse the question: what was already retrieved before a probe
            # that later exposed a partial state? Freeze the pool at enqueue.
            pair = thread, e["logical_target"]
            hits = previous_hits[pair]
            explicit = set(e["closure"])
            reachable = explicit.union(*(attached[t] for t in explicit))
            queued[e["probe_id"]] = dict(
                target=pair[1], probe_id=e["probe_id"], purpose=e["probe_purpose"],
                prior_hits=len(hits), prior_hits_same_attempt=len(attempt_hits[pair + (attempt,)]),
                prior_hits_in_explicit_provider_closure=sum(p in explicit for p,_,_ in hits),
                prior_hits_in_closure_with_libraries=sum(p in reachable for p,_,_ in hits))
        elif kind == "probe_finished":
            pair = thread, e["logical_target"]
            exact = pair + (attempt,)
            last[pair] = e
            snapshot = queued.pop(e["probe_id"])
            if e["status"] == "partial":
                partials.append(snapshot)
            if e["probe_purpose"] in ("proof", "helper"):
                last_local[pair] = last_attempt[exact] = e
                if e["status"] == "partial":
                    partial.add(pair)
                    partial_attempt.add(exact)
                if e["probe_purpose"] == "proof":
                    proof.add(pair)
                    proof_attempt.add(exact)
        elif kind == "retrieved":
            require(thread and attempt and len(e["target_ids"]) == 1, "Unbound retrieval")
            t, = e["target_ids"]
            pair = thread, t
            exact = pair + (attempt,)
            states = Counter(h["state"] for h in e["hits"])
            recent = last_local.get(pair, {})
            queries.append((t, dict(
                calls=1, empty=not e["hits"], no_selected=not states["selected"],
                selected=bool(states["selected"]), any_prior_probe=pair in last,
                any_prior_proof=pair in proof, any_prior_proof_same_attempt=exact in proof_attempt,
                any_prior_proof_or_helper=pair in last_local,
                any_prior_partial=pair in partial, any_prior_partial_same_attempt=exact in partial_attempt,
                last_probe_partial=last.get(pair, {}).get("status") == "partial",
                last_proof_or_helper_partial=recent.get("status") == "partial",
                last_proof_or_helper_partial_same_attempt=last_attempt.get(exact, {}).get("status") == "partial",
            )))
            if pair in partial:
                partial_examples.append(dict(target=t, retrieval=e["event_id"],
                    latest_local_probe=recent["probe_id"], purpose=recent["probe_purpose"],
                    latest_status=recent["status"], same_attempt=recent["attempt_id"] == attempt,
                    age_s=round((e["utc_ns"]-recent["utc_ns"])/1e9, 3), selected_hits=states["selected"]))
            for h in e["hits"]:
                p = h["id"]
                active = versions.get(p, libraries.get(p))
                state = "selected" if active else "draft" if p in drafts else "planned"
                require(h["state"] == state and h["version"] == (active or drafts.get(p)),
                        f"Temporal state/version mismatch at {e['event_id']}")
                category = state
                if state == "selected":
                    category = ("selected_library" if p in libraries else
                                "selected_contract" if h["name"] == names[p] else "selected_aux")
                    key = pair + (p, h["name"], active)
                    previous_hits[pair].add(key[2:])
                    attempt_hits[exact].add(key[2:])
                    earlier.add(key)
                    earlier_attempt.add(key + (attempt,))
                hit_types.append((t, category))
        elif kind == "helper_decision":
            t, = e["target_ids"]
            key = (thread, t, e["provider"], e["name"], e["version"])
            strict = key + (attempt,)
            pending[thread, t, attempt][e["provider"], e["name"]] = (
                (key, strict if strict in earlier_attempt else None)
                if key in earlier and e["choice"] == "import" else None)
            if key not in earlier:
                continue
            outcomes[key].update(("any_decision", e["choice"]))
            same = strict in earlier_attempt
            if same:
                outcomes_attempt[strict].update(("any_decision", e["choice"]))
            choices.append((t, e["choice"], same))
        elif kind == "job_submitted":
            batch = {}
            for t in e["target_ids"]:
                scope = thread, t, attempt
                require(scope not in submissions, "Ambiguous submission")
                submissions.add(scope)
                # Only the latest choice per provider/name before submission counts.
                batch[t] = [link for link in pending.pop(scope, {}).values() if link]
            jobs[e["job_id"]] = batch

    def summarize(group):
        stats = Counter()
        for t, row in queries:
            if t in group:
                stats.update(row)
        part = [r for r in partials if r['target'] in group]
        opportunities = {
            k: dict(events=sum(r[k] > 0 for r in part),
                    targets=len({r["target"] for r in part if r[k]}),
                    hit_probe_pairs=sum(r[k] for r in part))
            for k in ("prior_hits", "prior_hits_same_attempt", "prior_hits_in_explicit_provider_closure",
                      "prior_hits_in_closure_with_libraries")}
        def labels(keys, outcomes):
            pool = [k for k in keys if k[1] in group]
            counts = Counter(label for k in pool for label in outcomes.get(k, ()))
            for field in ("any_decision", "import", "import_then_accepted_direct_edge", "template", "reject"):
                counts.setdefault(field, 0)
            return dict(unique=len(pool), targets=len({k[1] for k in pool}),
                        distinct_keys_with_later_labels=counts)
        return dict(group_size=len(group), retrieval_targets=len({t for t, _ in queries if t in group}),
                    calls=stats, hits=Counter(h for t,h in hit_types if t in group),
                    partial_probes=dict(events=len(part), targets=len({r["target"] for r in part}), **opportunities),
                    selected_by_thread_target_name_version=labels(earlier, outcomes),
                    selected_also_by_attempt=labels(earlier_attempt, outcomes_attempt),
                    later_decision_rows=Counter(c for t,c,_ in choices if t in group),
                    later_decision_rows_same_attempt=Counter(c for t,c,same in choices if same and t in group))

    return dict(campaign=CAMPAIGN, timeline_sha256=digest(timeline), benchmark_sha256=digest(benchmark),
                events=len(events), append_order_inversions=inversions, commits=commits,
                partial_extensions=continuations(root,events),
                verified_published_candidate_versions=len(versions), verified_library_versions=len(libraries),
                groups={label:summarize(set(g)) for label,g in
                        [("all", names), ("high_probe", frozen["groups"]["high_probe"]),
                         ("both", frozen["groups"]["both"])]},
                queries_with_prior_partial=partial_examples,
                partial_probes_with_prior_selected_hits=[r for r in partials if r["prior_hits"]],
                units=dict(calls="pm find only, excluding handoff and get-library",
                           hits="Rows, including repeat candidates. Every version checked at event time.",
                           keys="Thread, consumer target, provider ID, declaration name, version; optionally attempt.",
                           labels="Later explicit decisions. Overlapping sets, no causal or kernel-use claim.",
                           direct_edge="Import declared after exposure before job, accepted direct dependency with same version.",
                           partial_probes="Selected find hits available before probe_queued. Explicit closure "
                                          "counts --dep only. Auxiliary text, manual prefixes and standalone "
                                          "--library may provide other facts. Reachability is not applicability.",
                           partial="Prior partial is a temporal opportunity only, not proof state availability or a cache hit."))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("campaign", type=Path, nargs="?", default=Path("reports") / CAMPAIGN)
    print(json.dumps(scan(cli.parse_args().campaign), indent=2, sort_keys=True))
