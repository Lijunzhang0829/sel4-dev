"""Run from repo root. Analyze metadata, not message payloads."""
from pathlib import Path
import json,collections as co,datetime as dt,re
d=next(Path('reports').glob('*adaptive*warm-002'))
def read(p):return json.loads((d/p).read_bytes())
s=read('work/state/refine/selected.json')
b=read('work/state/refine/board.json')
ts=sorted(map(json.loads,(d/'log/timeline.jsonl').open()),key=lambda e:e['utc_ns'])
def events(t):return [e for e in ts if e['event_type']==t]
jobs={e['job_id']:e for e in events('job_submitted')}
submit={k:jobs[e['job_id']]['utc_ns']/1e9 for e in events('selection_committed') for k in e['added']}
accept={k:e['utc_ns']/1e9 for e in events('selection_committed') for k in e['added']}
msgs=[];seen=set()
for f in sorted((d/'agent-home/.codex/sessions').glob('*/*/*/rollout*')):
 with f.open() as h:
  m=json.loads(next(h))['payload']['source'];role='main' if m=='exec' else m['subagent']['thread_spawn']['agent_path'].split('/')[-1]
  for l in h:
   if '"send_message"' not in l:continue
   e=json.loads(l);p=e['payload']
   if p.get('name')!='send_message' or p['call_id'] in seen:continue
   seen.add(p['call_id']);target=json.loads(p['arguments'])['target']
   msgs.append((dt.datetime.fromisoformat(e['timestamp'].replace('Z','+00:00')).timestamp(),role,'main' if target=='/root' else target.split('/')[-1]))
assert len(msgs)==857
owners=b['owners'].copy();needs={}
for e in reversed(b['events']):
 if e['action']=='assign':
  for k in e['ids']:owners[k]=e['previous']
for e in b['events']:
 if e['action']=='assign':
  for k in e['ids']:owners[k]=e['worker']
 if e['action']=='need':
  k=e['ids'][0];p=e['provider'];needs.setdefault((k,p),(e['time'],e['worker'],owners[p]))
assert owners==b['owners']
res={};F=events('retrieved');D=events('helper_decision')
for group in ['all','cross','open_cross','same']:
 rows=[]
 for (k,p),(t,x,y) in needs.items():
  if group=='same' and x!=y or 'cross' in group and x==y or group=='open_cross' and accept[p]<=t:continue
  row=dict(early=accept[p]>t,provider_before_submit=t<accept[p]<submit[k],imported=p in s[k]['imports'],imported_after_request=p in s[k]['imports'] and submit[k]>t,prior_find=any(e['agent_id']==x and e['utc_ns']/1e9<t and any(h['id']==p for h in e['hits']) for e in F))
  for w in (30,60,120):
   to={z for tm,r,z in msgs if r==x and abs(tm-t)<=w}
   row.update({str(w)+'_'+label:pred for label,pred in [('any',bool(to)),('owner',y in to),('only_owner',to=={y}),('multiple',len(to)>1),('four_plus',len(to)>=4)]})
  rows.append(row)
 res[group]=dict(n=len(rows),**{key:sum(r[key] for r in rows) for key in rows[0]})
def hit(e,exact):
 k=e['target_ids'][0]
 return any(f['target_ids']==[k] and f['utc_ns']<e['utc_ns'] and any(h['id']==e['provider'] and (not exact or h['name']==e.get('name')) for h in f['hits']) for f in F)
def ref(k,n):
 return bool(n and re.search(r"(?<![\w'])"+re.escape(n)+r"(?![\w'])", s[k]['aux']+'\n'+s[k]['proof']))
for label,dec in [('provider',[e for e in D if hit(e,False)]),('exact',[e for e in D if hit(e,True)]),('total',D)]:
 stats={}
 for c in ['import','template','draft','local','reject']:
  a=[e for e in dec if e['choice']==c];pairs=[(e['target_ids'][0],e['provider'],e.get('name')) for e in a]
  stats[c]=dict(n=len(a),named=sum(bool(n) for k,p,n in pairs),imported=sum(p in s[k]['imports'] for k,p,n in pairs),named_import_ref=sum(p in s[k]['imports'] and ref(k,n) for k,p,n in pairs),context=sum(e['reason']=='context' for e in a))
 res[label]=stats
for label in ('all','cross','open_cross','same','provider','exact','total'):print(label,res[label])
Path(__file__).with_name('routes.json').write_text(json.dumps(res,indent=2)+'\n')
spec={x['id']:x['name'] for x in read('task/benchmark.json')['contracts']}
res['exact_kind']=co.Counter((e['choice']+('_spec' if e.get('name')==spec[e['provider']] else '_aux')) for e in D if hit(e,True))
res['consumer_bound_hits']={}
for typ in ['aux','spec']:
 candidates={(e['target_ids'][0],h['id'],h['name']) for e in F if e['target_ids'] and e['utc_ns']/1e9<submit[e['target_ids'][0]] for h in e['hits'] if h['id'] in spec and h['state']=='selected' and (h['name']==spec[h['id']])==(typ=='spec')}
 res['consumer_bound_hits'][typ]=dict(unique=len(candidates),imported=sum(p in s[k]['imports'] for k,p,n in candidates),ref=sum(p in s[k]['imports'] and ref(k,n) for k,p,n in candidates))
print(res['exact_kind'],res['consumer_bound_hits'])
Path(__file__).with_name('routes.json').write_text(json.dumps(res,indent=2)+'\n')
