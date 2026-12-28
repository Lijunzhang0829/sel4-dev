"""Offline warm-002 retrieval coverage and direct call counts. Never emit messages."""
from pathlib import Path
import json,hashlib,collections as co,re
d=next(Path('reports').glob('*adaptive*warm-002'))
def read(p):return json.loads((d/p).read_bytes())
def libid(lib):return 'Library_'+hashlib.sha256(json.dumps(lib,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
s=read('work/state/refine/selected.json')
b=read('work/state/refine/board.json')
names={x['id']:x['name'] for x in read('task/benchmark.json')['contracts']}
es={(k,p) for k,v in s.items() for p in v['imports']}
ls={(k,libid(lib)) for k,v in s.items() for lib in v.get('libraries',[])}
a=sorted(map(json.loads,(d/'log/timeline.jsonl').open()),key=lambda e:e['utc_ns'])
def events(t):return [e for e in a if e['event_type']==t]
jobs={e['job_id']:e for e in events('job_submitted')}
submit={k:jobs[e['job_id']]['utc_ns'] for e in events('selection_committed') for k in e['added']}
assert s.keys()==submit.keys()
res={}
find=events('retrieved')
targeted=[e for e in find if e['target_ids']]
hits=[h for e in find for h in e['hits']]
res['retrieval']=dict(calls=len(find),nonempty=sum(bool(e['hits']) for e in find),targeted=len(targeted),targets=len({e['target_ids'][0] for e in targeted}),hits=len(hits),states=co.Counter(h['state'] for h in hits),kind=co.Counter('lib' if h['id'].startswith('Library_') else 'spec' if names[h['id']]==h['name'] else 'aux' for h in hits),max_rank=max(len(e['hits']) for e in find))
rank=co.defaultdict(list)
for e in targeted:
 k,=e['target_ids']
 for i,h in enumerate(e['hits'],1):
  rank[k,h['id']].append((i,h['state'],e['utc_ns']))
for label,edges in [('imports',es),('libraries',ls)]:
 cov={edge:[(i,st) for i,st,t in rank[edge] if t<submit[edge[0]]] for edge in edges}
 searched={e['target_ids'][0] for e in targeted if e['utc_ns']<submit[e['target_ids'][0]]}
 res[label]=dict(edges=len(edges),distinct_providers=len(set(p for k,p in edges)),consumers=len(set(k for k,p in edges)),searched_edges=sum(k in searched for k,p in edges),hits={n:sum(any(i<=n for i,st in vs) for vs in cov.values()) for n in [1,3,6,50]},verified=sum(any(st=='selected' for i,st in vs) for vs in cov.values()))
res['lib_users']=sorted(co.Counter(p for k,p in ls).values(),reverse=True)
res['decision']={}
for ch in ['import','template','local','draft','reject']:
 dec=[e for e in events('helper_decision') if e['choice']==ch]
 pairs=[(e['target_ids'][0],e['provider']) for e in dec]
 res['decision'][ch]=dict(n=len(dec),with_name=sum(bool(e.get('name')) for e in dec),distinct=len(set(pairs)),final_import=len(es&set(pairs)),prior_hit=sum(any(t<e['utc_ns'] for i,st,t in rank[p]) for e,p in zip(dec,pairs)),reasons=co.Counter(e['reason'] for e in dec))
res['board']={k:len(events(k)) for k in ['board_share','draft_read','board_need','board_note']}
res['messages']={};seen=set()
for f in sorted((d/'agent-home/.codex/sessions').glob('*/*/*/rollout*')):
 with f.open() as h:
  m=json.loads(next(h))['payload']['source'];role='main' if m=='exec' else m['subagent']['thread_spawn']['agent_path'].split('/')[-1]
  counts=co.Counter()
  for l in h:
   if '"send_message"' not in l:continue
   p=json.loads(l)['payload']
   if p.get('name')!='send_message' or p['call_id'] in seen:continue
   seen.add(p['call_id']);target=json.loads(p['arguments'])['target']
   counts['main' if target=='/root' else target.split('/')[-1]]+=1
  res['messages'][role]=counts
res['traffic']=dict(total=len(seen),from_main=sum(res['messages']['main'].values()),to_main=sum(x['main'] for x in res['messages'].values()),peer=sum(v for k,c in res['messages'].items() for p,v in c.items() if 'main' not in (k,p)))
Path(__file__).with_name('summary.json').write_text(json.dumps(res,indent=2)+'\n')
print({k:v for k,v in res.items() if k!='messages'})
accepted={k:e['utc_ns'] for e in events('selection_committed') for k in e['added']}
for label,edges in [('imports',es),('libraries',ls)]:
 first={p:min(accepted[k] for k,q in edges if p==q) if label=='libraries' else accepted[p] for p in {p for _,p in edges}}
 available={(k,p) for k,p in edges if first[p]<submit[k]}
 queried={(k,p) for k,p in available if any(e['target_ids']==[k] and first[p]<e['utc_ns']<submit[k] for e in targeted)}
 res[label].update(available=len(available),queried_while_available=len(queried),selected_hit_while_available=sum(any(st=='selected' and first[p]<t<submit[k] for i,st,t in rank[k,p]) for k,p in queried))
 print(label,res[label])
Path(__file__).with_name('summary.json').write_text(json.dumps(res,indent=2)+'\n')
