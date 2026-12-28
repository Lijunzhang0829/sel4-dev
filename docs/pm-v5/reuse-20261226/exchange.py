"""Read only reuse-001 timeline, selected state, and native envelopes. No message payloads exported."""
import collections as co
import csv
import hashlib
import json
import re
from pathlib import Path

d = Path("reports/proofmason-refine-reuse-a6-auto-8h-20261226-001")
out = Path(__file__).parent
s = json.loads((d / "work/state/refine/selected.json").read_bytes())
def readlog():
    seen=set()
    for e in map(json.loads,(d/"log/timeline.jsonl").open()):
        if e["event_id"] in seen: continue
        seen.add(e["event_id"])
        yield e
a=list(readlog())
def events(k):
    return [e for e in a if e['event_type']==k]
def target(e):return e['target_ids'][0]
def t(e):return e['utc_ns']
def ref(e):return e.get('reference_hash')
def csvout(name,rows):
    with (out/('exchange_'+name+'.csv')).open('w') as fp:
        w=csv.DictWriter(fp,fieldnames=list(rows[0]),lineterminator='\n')
        w.writeheader()
        w.writerows(rows)
jobs={e['job_id']:e for e in events('job_submitted')}
sel={k:e for e in events('selection_committed') for k in e['added']+e['replaced']}
sub={k:jobs[e['job_id']] for k,e in sel.items()}
assert sel.keys()==s.keys()
def raw_id(event):return hashlib.sha256(event['event_id'].encode()).hexdigest()
sends={ref(e):e for e in events('peer_exchange') if e['action']=='send'}
recvs=[e for e in events('peer_exchange') if e['action']=='receive']
paired=[r for r in recvs if ref(r) in sends and (send:=sends[ref(r)])['agent_id']==r['peer']
        and send["peer"]==r["agent_id"] and t(send)<t(r)]
strict={ref(r) for r in paired if target(sends[ref(r)])==target(r)}
pairs={ref(r) for r in paired}
res=dict(sends=len(sends),receives=len(recvs),paired_events=len(paired),unique=len(pairs),same_target=len(strict),cross_only=len(pairs-strict))
offers=[e for e in events('proof_file') if e['action']=='offer']
reads=[e for e in events('proof_file') if e['action']=='read']
files={raw_id(e):e for e in reads}
def cross(r):
    return [e for e in offers if t(e)<t(r) and e['agent_id']!=r['agent_id'] and e['file_hash']==r['file_hash']]
files_ok=[r for r in reads if cross(r) and t(r)<t(sub[target(r)])]
res['files']=dict(offers=len(offers),reads=len(reads),cross_prior=len(files_ok),same_target=sum(any(target(e)==target(r) for e in cross(r)) for r in files_ok),
                  bound_current=sum(r['candidate_version']==sel[target(r)]['versions'][target(r)] for r in files_ok))
dec=events('helper_decision')
latest={}
for e in dec:
    k=target(e)
    subm=sub[k]
    if t(e)<t(subm) and e['attempt_id']==subm['attempt_id'] and e['thread_id']==subm['thread_id']:
        latest[k,e['provider'],e.get('name')]=e
res['current']=len(latest)
msg=co.defaultdict(list)
for (k,p,n),e in latest.items():
    if (e['choice']=='import' and 'direct_message' in e['knowledge_sources'] and e.get('version')
        and e['version']==sel[k]['direct_dependencies'][k].get(p)):
        msg[k,p].append(e)
res['msg_edges']=len(msg)
def candidates(e):
    return [r for r in paired if ref(r)==ref(e) and e['thread_id']==r['thread_id'] and t(r)<t(e)]
def has_name(k,e):
    src=s[k]['proof']+'\n'+s[k]['aux']
    while '(*' in src:
        src2=re.sub(r'\(\*(?:(?!\(\*|\*\)).)*\*\)',' ',src,flags=re.S)
        if src2==src:break
        src=src2
    return bool(e.get('name') and re.search(r"(?<![\w'])"+re.escape(e['name'])+r"(?![\w'])",src))
rows=[];linked=[]
for (k,p),ds in sorted(msg.items()):
    flags=co.Counter()
    for e in ds:
        if ref(e) in files:flags['read_ref']=1
        if ref(e) in sends:flags['send_ref']=1
        if candidates(e):flags['same_thread']=1
        if not ref(e):flags['missing_ref']=1
        for r in candidates(e):
            if target(r)!=k:continue
            assert e["attempt_id"] and r["attempt_id"]
            send=sends[ref(r)]
            same_k=target(send)==k
            same_a=e['attempt_id']==r['attempt_id']
            flags['matched']=1
            if same_k:flags['same_target']=1
            if same_a:flags['same_attempt']=1
            if same_k and same_a:flags['strict']=1
            if target(send)==p:flags['sent_provider']=1
            if has_name(k,e):flags['named']=1
            linked.append(dict(consumer=k,provider=p,lemma=e.get('name'),sender=send['agent_id'],receiver=r['agent_id'],send_target=target(send),ref_prefix=ref(r)[:12],same_attempt=same_a,receive_to_decision_s=round((t(e)-t(r))/1e9,2),name_seen=has_name(k,e)))
    rows.append(dict(consumer=k,provider=p,agent=ds[0]['agent_id'],decisions=len(ds),**{q:flags[q] for q in 'strict same_attempt same_target matched sent_provider named same_thread read_ref send_ref missing_ref'.split()}))
res['evidence']={q:sum(r[q] for r in rows) for q in list(rows[0])[4:]}
res['unmatched']=dict(co.Counter((('other_target' if r['same_thread'] else 'file' if r['read_ref'] else 'send' if r['send_ref'] else 'missing' if r['missing_ref'] else 'other')) for r in rows if not r['matched']))
res['linked']=len(linked)
csvout('edges',rows)
csvout('chains',linked)
# Cross-target re-use is possible when the sender tagged its own provider.
# Treat it as a separate layer; never count it as a same-task match.
by_hash={}
sizes={e['file_bytes'] for e in reads}
for role in set(e['agent_id'] for e in offers+reads):
    if not re.fullmatch(r'[a-z]+',role):continue
    root=d/'work'/role
    if root.is_symlink():continue
    for file in root.rglob('*'):
        if file.is_symlink() or not file.is_file() or file.stat().st_size not in sizes:continue
        raw=file.read_bytes()
        by_hash[hashlib.sha256(raw).hexdigest()]=raw
def match(r):
    data=by_hash.get(r['file_hash'])
    if not data:return ''
    text=data.decode(errors='replace').strip()
    item=s[target(r)]
    if text and text in item['aux']:return 'aux'
    if text and text in item['proof']:return 'proof'
    if text and any(text in lib['aux'] for lib in item.get('libraries',[])):return 'library_aux'
    try: obj=json.loads(data)
    except ValueError:return ''
    if obj in item.get('libraries',[]):return 'lib_descriptor'
    if isinstance(obj,dict) and (obj==item or obj.get(target(r))==item):return 'candidate'
    return ''
for label,group in [('same', [r for r in files_ok if any(target(e)==target(r) for e in cross(r))]),
                    ('permissive',files_ok)]:
    sel_reads=[r for r in group if r['thread_id']==sub[target(r)]['thread_id'] and match(r)]
    uniq={(target(r),r['file_hash']):match(r) for r in sel_reads}
    res['files'][label]=dict(bound_targets=len({target(r) for r in group if r['candidate_version']==sel[target(r)]['versions'][target(r)]}),
        matched=len(sel_reads),unique=len(uniq),targets=len({k for k,h in uniq}),kinds=co.Counter(uniq.values()),
        earlier_only=sum(not any(target(r)==k and r['file_hash']==h and r['attempt_id']==sub[k]['attempt_id'] for r in sel_reads) for k,h in uniq))
file_chains=[]
for (k,h),kind in sorted(uniq.items()):
    rr=[r for r in sel_reads if target(r)==k and r['file_hash']==h]
    matching=[e for r in rr for e in cross(r)]
    file_chains.append(dict(target=k,sha_prefix=h[:12],reader=rr[0]['agent_id'],offerers=' '.join(sorted(set(e['agent_id'] for e in matching))),
                      content=kind,same_target=any(target(e)==k for e in matching),
                      same_attempt=any(r['attempt_id']==sub[k]['attempt_id'] for r in rr),
                      missing_attempt=any(not r['attempt_id'] for r in rr),
                      earliest_s_before_submit=round((t(sub[k])-min(t(r) for r in rr))/1e9,2)))
csvout('files',file_chains)
# Count native envelopes when session files are still available.
home=Path((d/'home-location').read_text().strip())/'.codex'
calls={};inbox={}
for folder in ('sessions','archived_sessions'):
    for path in (home/folder).rglob('rollout-*.jsonl'):
        with path.open() as f:
            source=json.loads(next(f))['payload']['source']
            role='/root' if source=='exec' else source['subagent']['thread_spawn']['agent_path']
            for line in f:
                if 'send_message' not in line and 'agent_message' not in line:continue
                e=json.loads(line);p=e['payload']
                if e['type']!='response_item':continue
                if p['type']=='function_call' and p['name']=='send_message':
                    dest=json.loads(p['arguments'])['target']
                    calls[p['call_id']]=(role,dest if dest.startswith('/') else role+'/'+dest)
                if p['type']=='agent_message' and p['recipient']==role and p['content'][0].get('text','').startswith('Message Type: MESSAGE\n'):
                    inbox[p['id']]=(p['author'],role)
if calls:res['native']=dict(sent=len(calls),received=len(inbox),same_route_counts=co.Counter(calls.values())==co.Counter(inbox.values()),peer=sum('/root' not in pair for pair in calls.values()))
res['overlap']=dict(older_only_targets=len({r['consumer'] for r in linked}),different_target_evidence=co.Counter('provider' if r['send_target']==r['provider'] else 'other' for r in linked if r['send_target']!=r['consumer']))
assert (res['current'],res['msg_edges'],res['evidence']['matched'])==(4234,37,16)
print(res)
(out/'exchange.json').write_text(json.dumps(res,indent=2)+'\n')
