"""Run from proofmason-v5 root on machine A. Raw sources remain outside the report."""
import csv,sys,bisect
from pathlib import Path
from collections import Counter,defaultdict
import json,datetime,os,math,re,hashlib
from zoneinfo import ZoneInfo
tz=ZoneInfo('America/Toronto')
def ts(t):return datetime.datetime.fromisoformat(t.replace('Z','+00:00')).timestamp() if isinstance(t,str) else t
def stamp(t):return datetime.datetime.fromtimestamp(ts(t),tz).strftime('%H:%M:%S')
def j(p):return json.loads(p.read_bytes())
def rows(p):
 with p.open('rb') as f:
  for l in f:
   yield json.loads(l)
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
R=Path('reports')
ctrl=R/'paired-12h-control-20261220'
dirs={'PM':R/'proofmason-resume-12h-20261220-001','CX':R/'codex-sameplan-resume-12h-20261220-001'}
def split(xs):
 i=next(i for i,x in enumerate(xs) if x['event_type']=='container_restarted')
 return [xs[:i],xs[i+1:]]
out=Path(__file__).resolve().parent
sys.path.insert(0,str(Path.cwd()))
from regen.v5.tooling.vero.isabelle.campaign_log import audit_timeline,verify_archive
from regen.v5.tooling.vero.isabelle.telemetry import normalize_usage
summary={}
def table(name,header):
 f=(out/name).open('w',newline='')
 w=csv.writer(f)
 w.writerow(header.split())
 return w.writerow
native=table("native.csv","arm phase start finish targets status resident elapsed_s returncode theories native_run_id failure_class")
probe=table("probe.csv","arm phase time actor targets lane status wait_s duration_s diagnostic_timeout probe_id")
network=table("network.csv","arm phase time source line kind role port quiet_s idle_s next_response_s")
gaps=table('gaps.csv','arm phase role start end seconds start_type end_type')
issues=table("events.csv","arm phase time source line kind value")
def quant(v):
 v=sorted(v)
 return [len(v),round(v[math.ceil(.95*len(v))-1],3),round(v[-1],3)] if v else []
def tm(e):return e['utc_ns']/1e9
def join(e):return ' '.join(e.get('target_ids',[]))
for label,d in dirs.items():
 log=d/'log';p=d/'work/state/refine'
 old=R/'paired-v5-20261220-001'/('proofmason' if label=='PM' else 'codex')
 ev=list(rows(d/'work/state/timeline.jsonl'))
 met=list(rows(log/'metrics/events.jsonl'))
 home=Path((d/'home-location').read_text())/'.codex'
 files=sorted((home/'sessions').rglob('*.jsonl'))

 sel=j(p/'selected.json')
 S=summary[label]={}
 edge=ts(j(log/'start.json')['started_at'])
 role={x['thread_id']:x['agent_id'] for x in ev if x['event_type']=='probe_queued' and x['thread_id']}
 ledger={x['response_id']:x['usage'] for x in met if x['kind']=='response_usage'}
 raw={};times=defaultdict(list); sessions=defaultdict(list);aborted=[]
 for file in files:
  tid=file.stem[-36:]
  for x in rows(file):
   t=ts(x['timestamp']);a=x.get('payload') or {};typ=x['type']
   sessions[tid].append((t,a.get('type',typ) if typ!='response_item' else a['type']))
   if typ=='token_usage_record':
    raw[a['response_id']]=normalize_usage(a['usage']);times[tid].append(t)
   if typ=='event_msg' and a.get('type')=='turn_aborted':aborted.append([role.get(tid),stamp(t),a.get('reason')])
 S['turn_abort']=aborted
 S['responses']=[len(raw),len(ledger),len(raw.keys()^ledger.keys()),sum(raw[k]!=ledger[k] for k in raw.keys()&ledger.keys()),sum(x['kind']=='response_usage' for x in met)-len(ledger)]
 S['archive_old']=verify_archive(old/'log')
 S['archive_resume']=verify_archive(log) if (log/'archive.json').exists() else None
 S['same_prefix']=list(rows(old/'log/metrics/events.jsonl'))==met[:sum(1 for _ in rows(old/'log/metrics/events.jsonl'))]
 S['selected']=len(sel);S['unchanged']=sum(sel.get(k)==v for k,v in j(old/'log/cutoff/selected.json').items())
 S['audit']=audit_timeline(ev,sel,j(log/'status.json')['run_id'])
 S['plan_hash']=S['audit']['plan_hashes']
 S['hash_drift']=[k for k,v in j(log/'environment-manifest.json')['files'].items() if k.startswith('/work/') and sha(d/k[1:])!=v]
 verified=set()
 for phase,es in enumerate(split(ev),1):
  L=old/'log' if phase==1 else log
  state=j(L/'status.json')
  start=ts(state['started_at']);end=min(ts(state.get('observed_at',state.get('finished_at'))),ts(state['deadline_at']))
  E=S[str(phase)]={'status':state['status'],'seconds':round(end-start),'selected':state['selected_targets']}
  E['swap_limit']=[j(L/f)['limits'].get('memory.swap.max') for f in ['environment-manifest.json','environment-end.json'] if (L/f).exists()]
  M=[x for x in met if x.get('invocation_id','').endswith(f':{phase:04}')]
  resources=[x for x in M if x['kind']=='resources']
  E['min_free_gib']=round(min(x['filesystems']['/work']['free_bytes'] for x in resources)/2**30,2)
  E['mem_peak_gib']=round(max(int(x['cgroup']['memory.peak']) for x in resources)/2**30,3)
  E['sample_intervals']=quant(y['timestamp']-x['timestamp'] for x,y in zip(resources,resources[1:]))
  swaps=[];oom=0
  for x in resources:
   cg=x['cgroup'];kills=int(dict(l.split() for l in cg['memory.events'].splitlines())['oom_kill'])
   if kills>oom:issues([label,phase,stamp(x['timestamp']),'metrics','', 'oom_kill_delta',kills-oom]);oom=kills
   if int(dict(l.split() for l in cg['memory.stat'].splitlines())['swapcached']):swaps.append(x['timestamp'])
  E['oom_kill']=oom
  E['swapcached']=[stamp(swaps[0]),stamp(swaps[-1])] if swaps else []
  E['transport']=Counter()
  for n,line in enumerate((L/f'stderr-{phase:04}.log').read_text().splitlines(),1):
   if not line.strip():continue
   tag=next((k for pattern,k in [('Killed','killed'),('responses_websocket','websocket'),('available models','model_list'),('cache TTL','cache_ttl'),('already exists','duplicate_peer'),('BrokenPipe','grpc_pipe')] if pattern in line),'other')
   E['transport'][tag]+=1;network([label,phase,stamp(line.split()[0]) if line.startswith("2026-") else "",'stderr',n,tag,'','','','',''])
  E['cli_failed']=Counter()
  for n,x in enumerate(rows(L/f'events-{phase:04}.jsonl'),1):
   if x['type'] in ['error','turn.failed']:
    msg=str(x.get('message',''))
    tag=next((k for pattern,k in [('tls handshake','tls'),('idle timeout','SSE'),('Transport error','transport'),('waiting for network','waiting')] if pattern in msg),'other')
    E['transport'][tag]+=1;network([label,phase,'','CLI',n,tag,'main','','','',''])
   a=x.get('item') or {}
   if x['type']=='item.completed' and a.get('status')=='failed':
    msg=a.get('aggregated_output','')
    tag=next((k for k in ['JSONDecodeError','syntax error near','No such file','Read-only file system','Permission denied','No space left','PROBE_ERROR'] if k in msg),'exit')
    issues([label,phase,'','CLI',n,tag,a.get('exit_code')]);E['cli_failed'][tag]+=1
  for tid,seq in sessions.items():
   valid=[(t,k) for t,k in seq if start<=t<=end]
   for (t,k),(u,v) in zip(valid,valid[1:]):
    if u-t>=180:gaps([label,phase,role.get(tid),stamp(t),stamp(u),round(u-t,1),k,v])
  def F(k):return [x for x in es if x['event_type']==k]
  E['check']=Counter()
  fin={x['native_run_id']:x for x in F('native_finished')}
  for r in F('native_started'):
   rid=r['native_run_id'];q=p/'runs'/rid;f=fin.get(rid,{})
   st=f.get('status','unfinished');res=j(q/'result.json') if (q/'result.json').exists() else {}
   rc=res.get('request_returncode',res.get('returncode'));m=j(q/'manifest.json') if (q/'manifest.json').exists() else {}
   tag=''
   if r['operation']!='build':
    E['check'][st]+=1
    if st=='passed' and res['status']=='passed' and rc==0 and all(sel.get(k)==v for k,v in m['inputs'].items()) and all(sha(q/'repo'/k)==v for k,v in m['files'].items()):verified.update(r['target_ids'])
   if st in ('failed','error'):
    diag=(q/'diagnostic.log').read_text(errors='replace')
    tag=next((k for k in ('service.json','Failed to finish','Failed to apply','syntax error','Undefined fact','exception THM','unresolved','Bad arguments','Excessive subgoal') if k in diag),'exit_'+str(rc))
   native([label,phase,stamp(tm(r)),stamp(tm(f)) if f else '',join(r) if r['operation']!='build' else 'BUILD',st,f.get('resident'),f.get('seconds'),rc,len(m.get('inputs',{})),rid,tag])
  E['gate']=Counter()
  for r in F('gate_released'):
   if r['returncode'] not in [0,1]:
    E['gate'][str(r['service'])+' '+str(r['returncode'])]+=1
    issues([label,phase,stamp(tm(r)),'gate','',r['service'],r['returncode']])
  E['queue']={k:quant(x[f] for x in F(k)) for k,f in [('probe_acquired','wait_seconds'),('resident_acquired','wait_s'),('job_claimed','age_s'),('gate_acquired','wait_s'),('memory_acquired','wait_s')]}
  E['queue']['first_claim']=quant(x['age_s'] for x in F('job_claimed') if x['number']==1)
  E['probe']=Counter();waits={x['probe_id']:x['wait_seconds'] for x in F('probe_acquired')}
  for x in F('probe_finished'):
   q=d/'work'/x['diagnostic']
   timeout=q.exists() and b'PROBE_ERROR Timeout' in q.read_bytes()
   E['probe']['ml_timeout' if timeout else x['status']]+=1
   probe([label,phase,stamp(tm(x)),x['agent_id'],join(x),x['lane'],x['status'],round(waits.get(x['probe_id'],0),3),round(x['seconds'],3),timeout,x['probe_id']])
 S['missing_receipts']=sorted(sel.keys()-verified)
 interventions=[(n,x) for n,x in enumerate(rows(ctrl/'network.jsonl'),1) if x.get('stage')==d.name]
 if label=='PM':
  for port,t,r in [(36760,'09:34:15','main'),(37082,'09:54:56','peer1')]:
   interventions.append(('',dict(event='manual',time='2026-12-20T'+t+'-05:00',port=port,thread=next(k for k,v in role.items() if v==r))))
 S['monitor']=Counter(x['event'] for n,x in interventions)
 S['cut_failed']=sum(not x['gone'] for n,x in interventions if x['event']=='socket_checked')
 for n,x in interventions:
  if x['event'] not in ('manual','disconnect','group_disconnect','silent'):continue
  t=ts(x['time']);tids=x.get('threads',[x.get('thread')]);dur=[]
  for tid in tids:
   seq=times[tid];i=bisect.bisect_right(seq,t)
   if i<len(seq):dur.append(round(seq[i]-t,1))
  network([label,2,stamp(t),'watch' if n else 'operator',n,x['event'],'+'.join(role.get(k,'?') for k in tids),x.get('port'),x.get('quiet',x.get('seconds')),x.get('idle'),min(dur) if dur else ''])
(out/'summary.json').write_text(json.dumps(summary,indent=2,ensure_ascii=False)+'\n')

