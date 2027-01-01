"""Attach a planning experiment only to a fresh private fork, before sealing its tools."""
from pathlib import Path

from .planning_handoff import current, load, progressive, expand
from .store import digest, encode, require

# Refine Planning experiment contract only. The checker itself remains configurable.
REFINE_PLANNING_SLOTS = 4


def check_slots(cp):
    require(cp.get('native_slots') == REFINE_PLANNING_SLOTS,
            'Refine Planning runs require the baseline 4 Isabelle slots')


PROMPT = 'task/CONTINUE.txt'
PLAN = 'task/replan.json'
DRIVER = 'task/replan.py'
NOTICE = b"""
Planning trial on the resumed branch. Preserve existing assignments, checks and jobs.
Run python3 -IB /task/replan.py main --record now. Include the command with each
peer's own worker name in every resume/spawn message. Refresh only when choosing new work,
after relevant dependency changes or handoff, or to report a stalled target.
Do not poll. Use --since VERSION. If deferring an owned suggestion, include
--skip TARGET --reason blocked|stalled|alternative on that next refresh.
Use complete for ready work and explore for new investigations. After repeated
failed probes switch goals or request help unless making concrete progress.
Queue pressure is telemetry only. Keep submitting ready proofs. Never delay
verified imports until a logical group seals. Review conflicts. Group labels are
revisable logical theories, null means undecided. Preserve ownership and verify
imports normally. Advice is optional. Use ./pm need and unneed for real changes.
"""


def install(stage, cp):
    check_slots(cp)
    from regen.v5.theory_plan import DEFAULT_SIMILARITY, plan
    require(cp['arm']=='proofmason' and cp['internal_engine']=='current' and
            not (stage/'task/verification-only').exists(), 'Planning requires current ProofMason')
    home = stage/'work/state/refine'
    attempted = set()
    imports, audit = {}, []
    board, selected, busy, count = current(home,attempted,imports)
    bench = load(stage/'task/benchmark.json')
    ids = {r['id'] for r in bench['contracts']}
    require(ids == board['owners'].keys() and selected | busy <= ids, 'Inconsistent assignment coverage')
    # Keep stable seed labels across checkpoints. Rank only unfinished targets.
    remaining = [r for r in bench['contracts'] if r['id'] not in selected]
    require(remaining, 'No open goals')
    proposal = plan(bench)
    seeds = {k:g['name'] for g in proposal['theories'] if len(g['contract_ids'])>1
             for k in g['contract_ids']}
    placement = expand(seeds,bench['contracts'],board['needs'],selected,imports=imports,audit=audit)
    groups = {k:g for k,g in placement.items() if k not in selected}
    pool = sorted(ids - selected - groups.keys())
    receipt = dict(snapshot=cp['internal_snapshot'], at=cp['consumed_seconds'],
                   benchmark=cp['benchmark_sha256'], board=cp['board_sha256'],
                   selection=cp['selected_sha256'], state=cp['internal_state'],
                   policy='progressive-v4', min_similarity=DEFAULT_SIMILARITY, slots=cp.get('native_slots',1), jobs=count, pending_targets=len(busy),
                   open_targets=len(remaining), ungrouped=len(pool), theories=len(set(groups.values())))
    handoffs = {w:progressive(seeds,board,selected,busy,w,contracts=bench['contracts'],
                            pressure=count>=receipt['slots'],attempted=attempted,placement=placement) for w in board['active_workers']}
    payload = dict(receipt=receipt, groups=seeds, initial_placement=placement, conflicts=audit, pool=pool, initial=handoffs)
    files = cp['tools']
    original = (stage/PROMPT).read_bytes()
    require(digest(original)==files[PROMPT] and NOTICE not in original, 'Unexpected resume prompt')
    for name, body in [(PLAN,encode(payload)),(DRIVER,Path(__file__).with_name('planning_handoff.py').read_bytes()),
                       (PROMPT,original+NOTICE)]:
        path = stage/name
        require(path.resolve()==path.absolute() and (name==PROMPT or not path.exists()), 'Unsafe planning overlay')
        path.write_bytes(body)
        files[name] = digest(body)
        if name not in cp['internal_changes']:
            cp['internal_changes'].append(name)
    cp['internal_planning'] = dict(receipt, plan=files[PLAN], original_prompt=digest(original))


def verify(stage, cp):
    trial = cp.get('internal_planning')
    if trial or cp.get('internal_route') == 'auto-v4':
        check_slots(cp)
    for name in (PLAN, DRIVER):
        require((stage/name).exists()==bool(trial), 'Unexpected planning files')
    if not trial:
        return
    for name in (PLAN, DRIVER, PROMPT):
        path = stage/name
        require(not path.is_symlink() and digest(path.read_bytes())==cp['tools'][name], 'Planning file changed')
    require(trial['plan']==cp['tools'][PLAN] and trial['snapshot']==cp['internal_snapshot']
            and trial['state']==cp['internal_state'], 'Planning binding mismatch')


def compare(left, right):
    for key in ('internal_route','internal_queue_workers','internal_snapshot','internal_engine','internal_state','selected_sha256','board_sha256',
                'benchmark_sha256','consumed_seconds','budget_seconds','native_slots','agent_threads',
                'image_digest','scheduling','internal_resident','internal_hot'):
        require(left.get(key)==right.get(key), 'Incompatible planning pair: '+key)
    a,b = left['tools'],right['tools']
    changed = {k for k in a.keys()|b.keys() if a.get(k)!=b.get(k)}
    require(changed=={PROMPT,PLAN,DRIVER} and right['internal_planning']['original_prompt']==a[PROMPT],
            'Unexpected planning pair differences')
    return sorted(changed)
