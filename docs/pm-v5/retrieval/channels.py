"""Recheck selected warm-002 handoffs. No message bodies or proof text in output."""
from pathlib import Path
from collections import defaultdict,Counter
from datetime import datetime
from zoneinfo import ZoneInfo
import json
d=next(Path("reports").glob("*adaptive*warm-002"))
w=d/"work"
def read(path):return json.loads(path.read_bytes())
def local(t):return datetime.fromtimestamp(t,ZoneInfo("America/Toronto")).strftime("%H:%M:%S")
board=read(w/"state/refine/board.json")
s=read(w/"state/refine/selected.json")
users=defaultdict(list)
for k,item in s.items():
    for lib in item.get("libraries",[]):
        users[json.dumps(lib,sort_keys=True)].append(k)
shared=[sorted(v) for v in users.values() if len(v)>1]
cross=[v for v in shared if len({board["owners"][k] for k in v})>1]
irq=read(w/"calculus/irq-lib.json")
assert irq["aux"]==(w/"calculus/0131.aux").read_text()
assert all(irq in s[k]["libraries"] and 'calc_irq_chain' in s[k]['proof'] for k in ('c0049','c0131'))
assert 'c0049' in s['c0131']['imports'] and 'c0131' not in s['c0049']['imports']
assert 'c0247' in s['c0038']['imports'] and 'isFinalCapability_corres' in s['c0038']['proof']+s['c0038']['aux']
assert (w/'main/xc/lib').read_text() in [l['aux'] for l in s['c0177']['libraries']]
assert 'main_xc_state' in s['c0177']['proof']+s['c0177']['aux']
assert 'calculus/irq-lib.json' in (w/'main/lib49').read_text() and '../main/xc/lib' in (w/'monad/yda.py').read_text()
rows=[];seen=set()
for f in sorted((d/'agent-home/.codex/sessions').glob('*/*/*/rollout*')):
    with f.open() as h:
        m=json.loads(next(h))['payload']['source']
        role='main' if m=='exec' else m['subagent']['thread_spawn']['agent_path'].split('/')[-1]
        for l in h:
            if '"send_message"' not in l:continue
            e=json.loads(l);p=e['payload']
            if p.get('name')!='send_message' or p['call_id'] in seen:continue
            seen.add(p['call_id'])
            dest=json.loads(p['arguments'])['target']
            dest='main' if dest=='/root' else dest.split('/')[-1]
            dt=datetime.fromisoformat(e['timestamp'].replace('Z','+00:00'))
            if dt.date().isoformat()!='2026-12-25':continue
            t=local(dt.timestamp())
            if ({role,dest}=={'main','calculus'} and '13:45'<t<'13:50') or ({role,dest}=={'relations','lattice'} and '13:41'<t<'13:42'):
                rows.append((t,'send_message',role,dest))
for e in board['events']:
    if e['seq'] in [202,218,227,242,243,257,261,264,266,268,728]:
        rows.append((local(e['time']),e['action'],e['worker'],'seq '+str(e['seq'])))
draft=Counter()
for e in map(json.loads,open(d/'log/timeline.jsonl')):
    k=e['event_type'];t=local(e['utc_ns']/1e9)
    if k=='draft_read':draft[e['agent_id']]+=1
    if k not in ('retrieved','helper_decision','job_submitted','selection_committed'):continue
    for x in set(e.get('added',e.get('target_ids',[]))) & {'c0049','c0131','c0038','c0247'}:
        if k=='retrieved' and not any(h['name']=='calc_irq_chain' for h in e['hits']):continue
        if k=='helper_decision' and e.get('name') not in ['calc_irq_chain','isFinalCapability_corres']:continue
        rows.append((t,k,x,e.get('choice','')))
res=dict(libraries=len(users),shared=shared,cross_owner=cross,draft_reader=draft,send_calls=len(seen),
         checks=['IRQ descriptor and named reference in both goals','c0038 references provider theorem','main/xc/lib equals c0177 library body'],
         selected_events_Toronto_20261225=sorted(rows))
Path(__file__).with_suffix('.json').write_text(json.dumps(res,indent=2)+'\n')
print(len(users),len(shared),len(cross),draft,len(seen),len(rows))
