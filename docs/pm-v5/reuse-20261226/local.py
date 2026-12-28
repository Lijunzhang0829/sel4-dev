"""Static audit of local and template decisions. Run from the repository root."""
from pathlib import Path
from collections import Counter,defaultdict
from functools import lru_cache
import re, hashlib,json,csv
src=Path('reports/proofmason-refine-reuse-a6-auto-8h-20261226-001')
out=Path(__file__).parent
def load(p):return json.loads((src/p).read_text())
def write(name,rows):
    with (out/f'local-{name}.csv').open('w') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]),lineterminator='\n')
        w.writeheader(); w.writerows(rows)
selected=load('work/state/refine/selected.json')
contracts={c['id']:c for c in load('task/benchmark.json')['contracts']}
decisions=[e for e in load('analysis/snapshot.json')['details']['decisions']
           if not e['superseded'] and any(o['current'] for o in e['outcomes']) and e['choice'] in ('local','template')]
assert Counter(e['choice'] for e in decisions)=={'local':1682,'template':790}
jobs={}; accepted={}; submitted={}
for line in (src/'log/timeline.jsonl').open():
    if not ('selection_committed' in line or 'job_submitted' in line): continue
    e=json.loads(line)
    if e['event_type']=='job_submitted':jobs[e['job_id']]=e['utc_ns']
    if e['event_type']=='selection_committed':
        for k in e['added']+e['replaced']:
            accepted[k]=e['utc_ns'];submitted[k]=jobs[e['job_id']]
assert set(selected)==set(accepted)
libraries={};libs=defaultdict(set)
for t,item in selected.items():
    for lib in item.get('libraries',[]):
        p='Library_'+hashlib.sha256(json.dumps(lib,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        libraries[p]=lib;libs[t].add(p)
        accepted[p]=min(accepted.get(p,accepted[t]),accepted[t])
def imports(k):return set((selected.get(k) or libraries[k])['imports'])|libs[k]
@lru_cache(None)
def closure(k):
    return imports(k).union(*(closure(p) for p in imports(k)))
def clean(s):
    while True:
        s,n=re.subn(r'\(\*(?:(?!\(\*|\*\)).)*\*\)',' ',s,flags=re.S)
        if not n:return s
# Quoted strings stay intact, including whitespace; don't split at tactic names inside strings.
tokens=re.compile(r'''"(?:\\.|[^"\\])*"|\\<[^>]*>|[\w']+|[^\s]''',re.S)
starts=re.compile(r"(?m)^[ \t]*(lemma|theorem|corollary|lemmas|definition|abbreviation|context|end|declare|locale|interpretation)\b")
helpers={'lemma','theorem','corollary'}
def extract(text):
    text=clean(text)
    hits=list(starts.finditer(text))
    for i,m in enumerate(hits):
        if m[1] not in helpers|{'definition','abbreviation','lemmas'}:continue
        part=text[m.end():hits[i+1].start() if i+1<len(hits) else None].strip()
        match=re.match(r"[\w']+",part)
        if match:
            yield match[0],m[1],tokens.findall(part[match.end():])
records={};idx=defaultdict(list);bytarget=defaultdict(list)
def add(t,n,kind,toks,stmt=None):
    if stmt is None:
        i=next((i for i,w in enumerate(toks) if w in {'proof','apply','by','using','unfolding'}),None)
        if i is None or kind not in helpers:stmt=();proof=[]
        else:stmt=tuple(toks[:i]); proof=toks[i:]
    else:proof=toks
    rec=(t,n)
    if rec in records:
        # Two constants in c0180 share names with their respective lemmas.
        assert kind in helpers and records[rec][0]=='definition',rec
    records[rec]=(kind,stmt,proof)
    if stmt and proof:
        if kind in helpers:idx[stmt].append(rec)
        bytarget[t].append(rec)
for t,item in {**selected,**libraries}.items():
    for n,kind,tt in extract(item['aux']):add(t,n,kind,tt)
    if t in contracts:
        add(t,contracts[t]['name'],'spec',tokens.findall(clean(item['proof'])),tuple(tokens.findall(clean(contracts[t]['statement']))[2:]))
def resolve(t,n):
    if (t,n) in records:return t,n
    matches=[(p,n) for p in libs[t] if (p,n) in records]
    if len(matches)==1:return matches[0]
    return None
def context(t):
    return contracts[t]['context'] if t in contracts else ['context begin interpretation Arch .'] if libraries[t]['arch'] else []
uses=defaultdict(set)
for t in selected:
    uses[t]=set(re.findall(r"[\w']+", clean(selected[t]['aux']+'\n'+selected[t]['proof'])))
def classify(k,n):
    if not n:return 'unnamed'
    r=resolve(k,n)
    if r:return ('aux_' if r[0]==k else 'library_')+records[r][0]
    if n in uses[k]:return 'text_only'
    return 'not_found'
@lru_cache(None)
def grams(rec):
    tt=records[rec][2]
    return set(zip(*(tt[i:] for i in range(5))))
def compare(r,t):
    a=grams(r)
    if len(a)<20:return 0,None
    top=(0,None)
    for u in bytarget[t]:
        b=grams(u)
        if len(b)<20:continue
        score=len(a&b)/len(a|b)
        if score>top[0]:top=score,u
    return top
rows=[]; mapping=defaultdict(list)
for e in decisions:
    t,p,n=e['target'],e['provider'],e['name']
    k=resolve(t,n);r=resolve(p,n) if p in selected or p in libraries else None
    score,u=compare(r,t) if r and e['choice']=='template' else (0,None)
    if k:mapping[k].append(e['choice'])
    rows.append(dict(target=t,choice=e['choice'],provider=p,name=n,reason=e['reason'],agent=e['agent_id'],
        target_match=classify(t,n),source=r[0] if r else '',source_kind=records[r][0] if r else '',
        source_before_submit=accepted[r[0]]<submitted[t] if r else '',match_name=u[1] if u else '',
        score=round(score,5),identical_proof=records[r][2]==records[u][2] if u else '',different_statement=records[r][1]!=records[u][1] if u else '',
        source_imported=r[0] in closure(t) if r else '',sources='+'.join(e['sources'])))
write('decisions',rows)
dupes=[]
for stmt,group in idx.items():
    for t,n in group:
        if t not in selected:continue
        for p,m in group:
            if p==t or accepted[p]>=submitted[t]:continue
            dupes.append(dict(target=t,name=n,earlier=p,earlier_name=m,same_header=context(t)==context(p),
                same_proof=records[t,n][2]==records[p,m][2],in_scope=p in closure(t),cycle=t in closure(p),
                decisions='+'.join(mapping[t,n]),proof_tokens=len(records[t,n][2])))
if dupes:write('duplicate',dupes)
summary={}
def stat(group):
    return dict(rows=len(group),targets=len({r['target'] for r in group}))
for choice in ('local','template'):
    dr=[r for r in rows if r['choice']==choice]
    a=summary[choice]=dict(size=stat(dr),where=Counter(r['target_match'] for r in dr),
        source=Counter(r['source_kind'] or 'missing' for r in dr),providerless=sum(r['provider']=='-' for r in dr),
        top=Counter(r['target'] for r in dr).most_common(5))
    matches=[r for r in dupes if choice in r['decisions'] and r['same_header'] and not r['cycle']]
    a['dup']={}
    for label,pairs in [('same_statement',matches),('same_proof',[r for r in matches if r['same_proof']]),
                        ('same_proof_in_scope',[r for r in matches if r['same_proof'] and r['in_scope']])]:
        a['dup'][label]=dict(pairs=len(pairs),helpers=len({(r['target'],r['name']) for r in pairs}),targets=len({r['target'] for r in pairs}))
def similarity(threshold):
    matches=[r for r in rows if r['choice']=='template' and r['score']>=threshold and r['different_statement'] and r['source_before_submit']]
    return dict(**stat(matches),same_proof=sum(r['identical_proof'] for r in matches),
                different_pairs=len({(r['target'],r['match_name']) for r in matches}))
summary['similarity']={t:similarity(t) for t in (.5,.7,.9)}
summary['all_declared']=Counter(rec[0] for rec in records.values())
summary['template_provider']=Counter('contract' if r['provider'] in selected else 'library' if r['provider'].startswith('Library') else '-' for r in rows if r['choice']=='template')
for t in ['c0080','c0061']:
    summary[t]=Counter(r['target_match'] for r in rows if r['choice']=='template' and r['provider']=='-' and r['target']==t)
# Validate batch provenance using only named declarations, without exporting receipt IDs.
for t,file in [('c0061','gamma/zreceipts'),('c0080','main/r80')]:
    names=set()
    for line in (src/'work'/file).read_text().splitlines():
        f=(src/'work'/line.split()[0]).resolve()
        if not f.is_relative_to((src/'work').resolve()):raise ValueError("outside work tree")
        names.update(re.findall(r"^(?:lemma|lemmas|abbreviation|definition)\s+([\w']+)",f.read_text(),re.M))
    observed={r['name'] for r in rows if r['target']==t and r['choice']=='template' and r['provider']=='-'}
    summary[t+'_file_loop']=dict(source_names=len(names),logged=len(observed),intersection=len(names & observed))
summary['template_preexisting']=sum(r['choice']=='template' and r['source_kind'] in ('lemma','spec') and r['source_before_submit'] for r in rows)
(out/'local-summary.json').write_text(json.dumps(summary,indent=2)+'\n')
