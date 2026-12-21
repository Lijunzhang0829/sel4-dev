"""Run from the proofmason-v5 root. No model, no original proof source export."""
from pathlib import Path as P
import zipfile,json,re,collections,datetime
z=zipfile.ZipFile(next(P('../semantic-base-repository-planning/reports').glob('codex-refine-astra63-medium-w3-c4-24h-20261215-001-logs.zip')))
ns=z.namelist()
def get(n):return z.read(n).decode()
a=P('reports/refine-v5-astra63-medium-w3-c4-2h-20261217-001')
b=json.loads(get('work/state/refine/selected.json'))
C=collections.Counter

import hashlib,sys
out=P(__file__).parent
def write(name,obj):
 (out/name).write_text(json.dumps(obj,ensure_ascii=False,indent=2,sort_keys=True)+'\n')
def digest(data):return hashlib.sha256(data).hexdigest()
A=json.loads((a/'task/benchmark.json').read_bytes())
B=json.loads(get('task/benchmark.json'))
def canonical(m):
 return [m['base_import'],[[c[k] for k in ('id','source_id','name','statement','context')] for c in m['contracts']]]
assert canonical(A)==canonical(B) and len(A['contracts'])==287
h=digest(json.dumps(canonical(A),separators=(',',':')).encode())
sys.path.insert(0,str(P('regen/v5/work').resolve()))
import board
workers=['main','peer1','peer2']
owners=board.plan(A['contracts'],workers)
assert set(owners)=={c['id'] for c in A['contracts']}
write('initial-plan.json',dict(input_sha256=h,workers=workers,owners=owners,
  order={w:[i for i,o in owners.items() if o==w] for w in workers}))
def sessions():
 for n in ns:
  if n.startswith('sessions/') and n.endswith('jsonl'):
   for i,l in enumerate(z.open(n),1):
    x=json.loads(l)
    if x['type']=='response_item' and x['payload']['type'] in ('function_call','custom_tool_call'):
     yield n,i,x['timestamp'],x['payload']

commands=[]
for n,i,t,v in sessions():
 if v['name']!='exec':continue
 if (n.endswith('3e46.jsonl') and i in (161,176,179,194)) or (n.endswith('a231.jsonl') and i==250):
  snippets=[l for l in v['input'].splitlines() if re.search(r'153\.aux|arch/draft (169|63|146) |for ext in aux proof',l)]
  snippets=[l.split('(`')[-1].split('`')[0].split('; grep -n')[0] for l in snippets]
  commands.append(dict(file=n,line=i,utc=t,snippets=snippets))
assert len(commands)==5
checks=[]
for i,l in enumerate(get('work/state/refine/checks.jsonl').splitlines(),1):
 x=json.loads(l)
 if x['status']=='passed' and x['target'] in ('c0153','c0169','c0063','c0146'):
  checks.append(dict(line=i,**{k:x[k] for k in ('run','target','started','finished','status','filled')},final_imports=b[x['target']]['imports']))
assert len(checks)==4 and 'sched_getObject' in get('work/arch/sched.temp') and 'sched_getObject' in b['c0169']['aux']+b['c0169']['proof']
start=json.loads(get('log/metrics/events.jsonl').splitlines()[0])['timestamp']
def probes(data,cut):
 s={};times=[];wait=[]
 for l in data.splitlines():
  x=json.loads(l)
  if x['time']>cut:continue
  if x['status']=='running':s[x['run']]=x;continue
  st=s[x['run']];times.append(x['time']-st['time'])
  if 'queued' in st:wait.append(st['time']-st['queued'])
 def stats(t):return dict(n=len(t),p95=sorted(t)[int(.95*(len(t)-1))],maximum=max(t)) if t else None
 return dict(execution_s=stats(times),queue_s=stats(wait),first_start=min(x['time'] for x in s.values()))
bp={n:probes(get(n),start+7200) for n in ns if n.endswith('/probes.jsonl')}
f=a/'work/state/refine'
rows=[]
for i,l in enumerate((f/'checks.jsonl').read_text().splitlines(),1):
 x=json.loads(l)
 if x['status']!='passed' or x['operation']!='check-batch':continue
 d=(f/'runs'/x['run']/'diagnostic.log').read_text()
 pairs=re.findall(r'### theory "Refine_Proofs.Goal_(c\d+)"\s+### ([\d.]+)s elapsed',d)
 assert sorted(k for k,v in pairs)==sorted(x['filled'])
 rows.append(dict(line=i,run=x['run'],finished=x['finished'],wall_s=x['seconds'],
   target_s={k:float(v) for k,v in pairs if k in x['targets']},
   dependency_s={k:float(v) for k,v in pairs if k not in x['targets']}))
summary=json.loads((a/'analysis.json').read_bytes())
write('evidence.json',dict(input_sha256=h,benchmark_ids=[A['benchmark_id'],B['benchmark_id']],
 B=dict(archive=P(z.filename).name,commands=sorted(commands,key=lambda x:x['utc']),checks=checks,probes=bp,
        start=start,helper='sched_getObject',notes=['work/arch/NOTES.md','work/RUN.md']),
 A=dict(report=a.name,batches=rows,probes=probes((f.parent/'probe/probes.jsonl').read_text(),float('inf')),
        metrics={k:v for k,v in summary.items() if k!='windows'})))
print(C(owners.values()),len(rows),commands)

