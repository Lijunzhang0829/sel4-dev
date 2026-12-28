"""Post-hoc scheduling over archived independent, state-ready Isabelle method branches."""
from collections import Counter
from gzip import open as gzopen
from hashlib import sha256
import json
from math import ceil
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[1] / 'lemma-assessment/trials.jsonl.gz'
WIN = {'closed', 'cheap'}
BUDGETS = {'10ms': 10000, '50ms': 50000, '100ms': 100000, 'uncapped': None}


def actions(methods, local_first):
    # Equality metadata is implicit in which operations the logger generated.
    yield 'local'
    if local_first:
        yield 'simp'
    for name in sorted(methods['facts'], key=lambda n: methods['facts'][n][0])[:3]:
        yield 'rule:' + name
        if 'sym:' + name in methods['trials']:
            yield 'sym:' + name
            yield 'subst:' + name
    if not local_first:
        yield 'simp'


def replay(methods, local_first, cap):
    us = methods['rank_us']
    calls, candidates, residual, uncertain = 0, 0, False, False

    def outcome(code, action):
        return dict(result=code, last=action.split(':')[0], elapsed_us=us,
                    calls=calls, facts=candidates, residual_seen=residual, timeout_seen=uncertain)

    if cap is not None and us >= cap:
        us = cap
        return outcome('unknown_budget', 'rank')
    for action in actions(methods, local_first):
        if cap is not None and us == cap:
            return outcome('unknown_budget', 'deadline')
        calls += 1
        candidates += int(action.startswith('rule:'))
        code, _, _, cost = methods['trials'][action]
        assert cost >= 0
        us += cost
        if cap is not None and us > cap:
            # Do not inspect the outcome if the deadline precedes its return.
            us = cap
            return outcome('unknown_budget', action)
        if code in WIN:
            return outcome(code, action)
        residual |= code == 'residual'
        uncertain |= code == 'timeout'
    return outcome('unknown_method_timeout' if uncertain else 'not_closed', 'exhausted')


def aggregate(states, local_first, cap):
    by_id = {x['id']:replay(x['methods'], local_first, cap) for x in states}
    costs = sorted(r['elapsed_us'] for r in by_id.values())
    counts = Counter(r['result'] for r in by_id.values())
    winners = {i for i,r in by_id.items() if r['result'] in WIN}
    extra = [x['id'] for x in states if x['id'] in winners
             and all(x['methods']['trials'][m][0] in ('failed','same','residual')
                     for m in ('local','simp'))]
    out = dict(n=len(states), closed=counts['closed'], cheap=counts['cheap'],
               solved=len(winners), verified_extra_vs_local_and_simp=len(extra),
               extra_ids=extra, unknown_budget=counts['unknown_budget'],
               unknown_method_timeout=counts['unknown_method_timeout'],
               not_closed=counts['not_closed'], residual_seen=sum(r['residual_seen'] for r in by_id.values()),
               wins_by_method=dict(Counter(by_id[i]['last'] for i in winners)),
               calls_started=sum(r['calls'] for r in by_id.values()),
               candidates_started=sum(r['facts'] for r in by_id.values()),
               simulated_total_s=round(sum(costs)/1e6, 6),
               simulated_ms={f'p{q}':costs[ceil(len(costs)*q/100)-1]/1000 for q in (50,90,95,99)})
    assert out['solved']+out['unknown_budget']+out['unknown_method_timeout']+out['not_closed']==len(states)
    return out,winners


def compare(states):
    results = {}
    baseline = {}
    for key,limit in reversed(BUDGETS.items()):
        a, aw = aggregate(states, False, limit)
        b, bw = aggregate(states, True, limit)
        if limit is None:
            assert aw == bw
            baseline = aw
        assert aw <= baseline and bw <= baseline
        results[key] = dict(rule_first=a, simp_first=b, both=len(aw & bw),
                            only_rule_first=len(aw-bw), only_simp_first=len(bw-aw),
                            missed_by_both=len(baseline-(aw|bw)))
    return results


def main():
    with gzopen(SOURCE) as f:
        all_states = list(map(json.loads,f))
    assert len(all_states) == len({e['id'] for e in all_states}) == 1252
    ready = [e for e in all_states if e['methods']['status']=='ok']
    eligible = [e for e in ready if e['methods']['visible']]
    for row in eligible:
        m = row['methods']
        assert sorted(v[0] for v in m['facts'].values())==list(range(1,m['visible']+1))
        assert all(('sym:'+k in m['trials'])==('subst:'+k in m['trials']) for k in m['facts'])
    data = dict(source=str(SOURCE.relative_to(HERE.parents[3])),
                sha256=sha256(SOURCE.read_bytes()).hexdigest(),
                population=dict(archive=len(all_states),methods_status=dict(Counter(e['methods']['status'] for e in all_states)),
                                ready_without_visible=len(ready)-len(eligible),ready_with_visible=len(eligible),
                                targets=len({e['target'] for e in eligible})),
                notes=[
                    "Offline simulation using recorded methods trials at the same state. No new Isabelle execution. Not measured policy latency, import expense, or LLM savings.",
                    "All states pay recorded rank_us first. Both policies try assumption | rule refl, then either candidates before default simp (rule_first), or default simp before candidates (simp_first).",
                    "Candidates follow recorded rank; at most three facts. For each try rule then, only on equality facts, sym and subst. No selection on duration, success, commands or heldout labels.",
                    "Stop on closed or cheap. closed removes the leading goal and preserves the original tail. cheap additionally discharges up to four generated obligations using the logged trivial steps. Neither verifies the full contract.",
                    "Each new trial restarts from the original goal state. residual_seen counts states with at least one returned residual, including later wins. Residual, failed and other never count as wins.",
                    "Independent trial times in microseconds are summed to an ideal hard deadline and clipped there. Crossing discards the operation outcome and returns unknown_budget. Initial state preparation, load_us, waiting, and dispatch are excluded.",
                    "Original per-method soft timeouts are unknown. Continue independent actions if budget remains; an exhausted plan with a recorded timeout is unknown_method_timeout. Uncapped removes only the simulated deadline.",
                    "verified_extra_vs_local_and_simp is post-hoc evidence among wins with both archived controls explicitly failed, same or residual. No control labels were consulted to choose the next trial.",
                    "Synthetic cuts and natural partial stops are separate panels of the same eligible sample. Visible facts may never have been retrieved by an agent. States within targets are correlated."
                ],
                all_visible=compare(eligible),
                by_kind={kind:compare([e for e in eligible if e['kind']==kind])
                         for kind in sorted({e['kind'] for e in eligible})})
    HERE.joinpath('states.json').write_text(json.dumps(data, indent=2,sort_keys=True)+'\n')
    for group,panel in [('all',data['all_visible']),*data['by_kind'].items()]:
        for budget,row in panel.items():
            keys=('closed','cheap','unknown_budget','unknown_method_timeout','verified_extra_vs_local_and_simp','simulated_total_s')
            print(group,budget,[[row[k][v]for v in keys] for k in ('rule_first','simp_first')],row['only_rule_first'],row['only_simp_first'])


if __name__=='__main__':
    main()
