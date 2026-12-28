"""Run from repository root. Uses only thread metadata, events and job/board records."""
import json,csv
from collections import Counter
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
zone=ZoneInfo('America/Toronto')
def local(t):
 if isinstance(t,str): t=datetime.fromisoformat(t.replace('Z','+00:00')).timestamp()
 return datetime.fromtimestamp(t,zone).strftime('%Y-%m-%d %H:%M:%S')
def read(p):return json.loads(p.read_bytes())
def save(name,rows):
 with Path(__file__).with_name(name+'.csv').open('w') as f:
  w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
tasks=[];agents=[];moves=[]
pair=Path('reports/paired-v5-20261220-001')
for tag,d in [('pm',pair/'proofmason'),('codex',pair/'codex'),('warm',next(Path('reports').glob('*adaptive*warm-002')))]:
 print(tag)
 r=d/'work/state/refine'
 b=read(r/'board.json');events=b['events'];final=b['owners'];before=final.copy()
 names={x['id']:x['name'] for x in read(d/'task/benchmark.json')['contracts']}
 for e in reversed(events):
  if e['action']=='assign':
   for k in e['ids']:
    assert before[k]==e['worker'];before[k]=e['previous']
 if (d/'task/initial-plan.json').exists():
  assert before=={k:a for a,ids in read(d/'task/initial-plan.json')['order'].items() for k in ids}
 for e in events:
  if e['action']=='assign':
   moves.append(dict(run=tag,at=local(e['time']),old=e['previous'],new=e['worker'],n=len(e['ids']),targets=' '.join(e['ids'])))
 a=[json.loads(l) for l in open(d/'log/timeline.jsonl') if 'job_submitted' in l or 'selection_committed' in l or 'board_assign' in l or 'board_need' in l or 'board_share' in l]
 jobs={e['job_id']:e for e in a if e['event_type']=='job_submitted'}
 threads={e['thread_id']:e['agent_id'] for e in jobs.values()}
 selected={}
 for e in a:
  if e['event_type']=='selection_committed':
   assert not e['removed'] and not e['replaced']
   j=jobs[e['job_id']]
   for k in e['added']:
    assert k in j['target_ids'] and k not in selected
    selected[k]=(j['agent_id'],local(e['utc_ns']/1e9))
 assert selected.keys()==read(r/'selected.json').keys()
 print('owner mismatch',sum(final[k]!=v[0] for k,v in selected.items()),'assignments by',Counter(e['agent_id'] for e in a if e['event_type']=='board_assign'))
 for k in sorted(names):
  who,when=selected.get(k,('',''))
  tasks.append(dict(run=tag,id=k,name=names[k],initial=before[k],owner=final[k],submitter=who,accepted=when))
 base=Path((d/'home-location').read_text().strip())/'.codex/sessions'
 for f in sorted(base.glob('*/*/*/rollout-*.jsonl')):
  with f.open() as h:
   meta=json.loads(next(h));p=meta['payload'];tid=p['id'];who=threads[tid]
   for line in h:
    if '"task_complete"' in line or '"turn_aborted"' in line:
     e=json.loads(line)
     if e['type']=='event_msg' and e['payload']['type'] in ('task_complete','turn_aborted'):end=e
  own=[k for k,v in selected.items() if v[0]==who]
  count=lambda typ:sum(e['event_type']==typ and e['agent_id']==who for e in a)
  agents.append(dict(run=tag,role=who,nickname=p.get('agent_nickname') or '',created=local(meta['timestamp']),last_turn=local(end['timestamp']),status=end['payload']['type'],initial=Counter(before.values())[who],final=Counter(final.values())[who],accepted=len(own),last_accept=max(selected[k][1] for k in own),submitted_jobs=count('job_submitted'),need=count('board_need'),share=count('board_share')))
  print(*list(agents[-1].values())[1:])
  if tag=='warm':print([names[k] for k in own[:3]],names[own[-1]])
 assert sum(row['accepted'] for row in agents if row['run']==tag)==len(selected)
save('agents',agents);save('targets',tasks);save('transfers',moves)
