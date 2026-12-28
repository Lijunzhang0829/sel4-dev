"""Aggregate session metadata only. Run from repo root."""
from pathlib import Path
import json,csv,hashlib,re
from collections import defaultdict
from datetime import datetime
def stamp(s):return datetime.fromisoformat(s.replace('Z','+00:00')).timestamp()
def payload(x):
 if isinstance(x,list):x=''.join(i.get('text','') for i in x)
 return re.sub(r'^Script (?:completed|running[^\n]*)\nWall time [^\n]*\n(?:Output:\n)?','',x).strip()
rows=[]
root=Path('reports/paired-v5-20261220-001')
for tag,d in [('warm',next(Path('reports').glob('*adaptive*warm-002'))),('pm',root/'proofmason'),('codex',root/'codex')]:
 base=Path((d/'home-location').read_text().strip())/'.codex/sessions'
 owners=json.loads((d/"work/state/refine/board.json").read_bytes())["owners"]; usage=defaultdict(list);outputs={};spawn={};meta={};compact={}
 for e in map(json.loads,open(d/'log/accounting.jsonl')):
  if e['kind']=='response_usage':usage[e['thread_id']].append(e)
 for f in sorted(base.glob('*/*/*/rollout-*.jsonl')):
  with f.open() as h:
   m=json.loads(next(h));p=m['payload'];tid=p['id'];parent=None;role='main'
   if isinstance(p['source'],dict):
    a=p['source']['subagent']['thread_spawn'];role=a['agent_path'].split('/')[-1];parent=a['parent_thread_id']
   meta[tid]=role,parent,stamp(m['timestamp'])
   out=outputs[tid]={}
   for line in h:
    e=json.loads(line);q=e['payload']
    if e['type']=='compacted':compact.setdefault(tid,stamp(e['timestamp']))
    if e['type']!='response_item':continue
    if not parent and q.get('type')=='function_call' and q.get('name','').endswith('spawn_agent'):
     args=json.loads(q['arguments']);spawn[args['task_name']]=args.get('fork_turns','omitted')
    if q.get('type')!='custom_tool_call_output':continue
    txt=payload(q['output'])
    out[q['call_id']]=(hashlib.sha256(txt.encode()).digest(),len(txt),stamp(e['timestamp']),set(re.findall(r"\bc[0-9]{4}\b",txt)) & owners.keys())
 assert outputs
 own={t:{k:v for k,v in out.items() if not meta[t][1] or k not in outputs[meta[t][1]]} for t,out in outputs.items()}
 first={}
 for tid,o in own.items():
  for h,n,t,ids in o.values():
   if n>=256:first[h]=min(first.get(h,(t,tid)),(t,tid))
 for tid,(role,parent,start) in meta.items():
  u=sorted(usage[tid],key=lambda e:e['timestamp'])
  x=u[0]['usage'];i=x['input_tokens'];c=x['cached_input_tokens']
  prev=outputs.get(parent,{})
  inherited=[n for k,(h,n,t,ids) in outputs[tid].items() if k in prev and prev[k][0]==h]
  seen=set().union(*(v[3] for k,v in prev.items() if k in outputs[tid]))
  before=[v for v in prev.values() if v[2]<start]
  later=[(h,n) for h,n,t,ids in own[tid].values() if n>=256]
  dup=[n for h,n in later if first[h][1]!=tid]
  pre=[e for e in u if e['timestamp']<compact.get(tid,1e20)]
  rows.append(dict(run=tag,role=role,fork_turns=spawn.get(role,'-'),input=i,cached=c,uncached=i-c,parent_prior_outputs=len(before),matched_outputs=len(inherited),matched_chars=sum(inherited),mentioned_ids=len(seen),final_owned_mentions=sum(owners[k]==role for k in seen),own_large_outputs=len(later),cross_thread_same=len(dup),own_chars=sum(n for h,n in later),same_chars=sum(dup),first_compact_min=round((compact[tid]-start)/60,1) if tid in compact else '',before_compact_responses=len(pre),responses=len(u)))
  print(*rows[-1].values())
with Path(__file__).with_name('context.csv').open('w') as f:
 w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
