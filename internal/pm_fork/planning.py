"""Attach a planning experiment only to a fresh private fork, before sealing its tools."""
from pathlib import Path

from .planning_handoff import current, load, advise
from .store import digest, encode, require

PROMPT = 'task/CONTINUE.txt'
PLAN = 'task/replan.json'
DRIVER = 'task/replan.py'
NOTICE = b"""
Planning trial on the resumed branch. Preserve existing assignments, checks and jobs.
Run python3 -IB /task/replan.py main and relay these instructions to each active or
new peer with its own worker name. Refresh after a handoff or dependency change.
Use complete for goals without outstanding requests and explore to investigate
missing dependencies. Both lists are advisory. A null group is an open grouping
question. See /task/replan.json for initial groups. Verify all imports normally.
"""


def install(stage, cp):
    from regen.v5.theory_plan import plan
    require(cp['arm']=='proofmason' and cp['internal_engine']=='current' and
            not (stage/'task/verification-only').exists(), 'Planning requires current ProofMason')
    home = stage/'work/state/refine'
    board, selected, busy, count = current(home)
    bench = load(stage/'task/benchmark.json')
    ids = {r['id'] for r in bench['contracts']}
    require(ids == board['owners'].keys() and selected | busy <= ids, 'Inconsistent assignment coverage')
    # Plan only the unfinished inventory, without using proof text or future events.
    remaining = [r for r in bench['contracts'] if r['id'] not in selected]
    require(remaining, 'No open goals')
    proposal = plan(dict(bench, contracts=remaining))
    groups = {k:g['name'] for g in proposal['theories'] if len(g['contract_ids'])>1
              for k in g['contract_ids']}
    pool = sorted(ids - selected - groups.keys())
    receipt = dict(snapshot=cp['internal_snapshot'], at=cp['consumed_seconds'],
                   benchmark=cp['benchmark_sha256'], board=cp['board_sha256'],
                   selection=cp['selected_sha256'], state=cp['internal_state'],
                   policy='open-groups-v1', jobs=count, pending_targets=len(busy),
                   open_targets=len(remaining), ungrouped=len(pool), theories=len(set(groups.values())))
    handoffs = {w:advise(groups,board,selected,busy,w) for w in board['active_workers']}
    payload = dict(receipt=receipt, groups=groups, pool=pool, initial=handoffs)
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
    for key in ('internal_snapshot','internal_engine','internal_state','selected_sha256','board_sha256',
                'benchmark_sha256','consumed_seconds','budget_seconds','native_slots','agent_threads',
                'image_digest','scheduling','internal_resident','internal_hot'):
        require(left.get(key)==right.get(key), 'Incompatible planning pair: '+key)
    a,b = left['tools'],right['tools']
    changed = {k for k in a.keys()|b.keys() if a.get(k)!=b.get(k)}
    require(changed=={PROMPT,PLAN,DRIVER} and right['internal_planning']['original_prompt']==a[PROMPT],
            'Unexpected planning pair differences')
    return sorted(changed)
