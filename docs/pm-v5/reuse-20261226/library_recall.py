"""Frozen retrieval replay. No model, network or prover. No saved query strings."""
from collections import Counter, defaultdict, namedtuple
from pathlib import Path
import csv
import json
import re
import sys

from library import HERE, DEFAULT as D, digest, tokens, uncomment, save_csv
from functools import lru_cache
from query_source import recover


def load(name):
    return json.loads((D/name).read_bytes())


def rows(file):
    with (HERE/file).open() as src:
        return list(csv.DictReader(src))


# Use the archived lexical functions only; never instantiate a Board or Inventory.
import hashlib
for file, expected in load('manifest.json').items():
    if file.startswith('work/') and file.endswith('.py'):
        assert hashlib.sha256((D/file).read_bytes()).hexdigest()==expected
sys.path.insert(0,str(D/'work'))
from board import terms, declarations
from native import libraries

sel = load('work/state/refine/selected.json')
spec = {c['id']:c for c in load('task/benchmark.json')['contracts']}
assert len(sel)==len(spec)==287
lib = {p:l for item in sel.values() for p,l in libraries(item).items()}
versions = {p:digest(v,'\n') for p,v in sel.items()} | {p:p[8:] for p in lib}
queries, actions, pub, jobs, commits = [], {}, {}, {}, {}
reads, hints = [], []
drafts = defaultdict(list)
with (D/'log/timeline.jsonl').open() as stream:
    for i,e in enumerate(map(json.loads,stream)):
        k = e['event_type']
        e['i'] = i
        if k=='selection_committed':
            assert not e['removed'] and not e['replaced']
            for p in e['added']:
                assert digest(sel[p])==e['versions'][p]
                commits[p]=e
                pub[p]=i
                for l in libraries(sel[p]):
                    pub.setdefault(l,i)
        elif k=='job_submitted':
            jobs[e['job_id']]=e
        elif k=='helper_decision':
            actions[e['event_id']]=e
        elif k=='retrieved':
            queries.append(e)
        elif k=='board_share':
            drafts[e['target_ids'][0]].append((i,e['version']))
        elif k=='library_read':
            reads.append(e)
        elif k=='worker_handoff':
            hints.append(e)
assert pub.keys()==versions.keys()
submitted={t:jobs[c['job_id']] for t,c in commits.items()}
query_text = recover(D,{e['query_hash'] for e in queries})
assert len(query_text)==252 and len(queries)==355, 'Original run tool-call records needed to rerank'


def statement(text):
    # A lexical proxy for statement-only scoring. Keep quoted propositions intact.
    text=uncomment(text)
    for m in re.finditer(r'"(?:\\.|[^"\\])*"|\b(?:apply|by|proof|unfolding|using)\b',text,re.S):
        if not m[0].startswith('"'):
            return text[:m.start()].strip()
    return text.strip()


Candidate = namedtuple('Candidate','p n state version kind base title head')
def entries(p,state,ver,body):
    listing = list(declarations(body))
    if p in spec:
        listing.insert(0,(spec[p]['name'],spec[p]['statement']))
    for n,txt in listing:
        head = txt if p in lib else re.split(r'(?m)^\s*(?:by|apply|proof)\b',txt)[0]
        kind = 'library' if p in lib else 'spec' if n==spec[p]['name'] else 'aux'
        yield Candidate(p,n,state,ver,kind,terms(head),terms(n),terms(statement(txt)))


live={p:list(entries(p,'selected',versions[p],item['aux'])) for p,item in (sel|lib).items()}
planned={p:list(entries(p,'planned',None,'')) for p in spec}
draft_bank={v:list(entries(p,'draft',v,load('work/state/refine/drafts/'+v+'.json')))
            for p,ls in drafts.items() for _,v in ls}
def pool(i,t):
    for p in spec:
        if p==t:
            continue
        if pub[p]<i:
            yield from live[p]
        else:
            latest=max((d for d in drafts.get(p,[]) if d[0]<i),default=None)
            yield from draft_bank[latest[1]] if latest else planned[p]
    for p in lib:
        if pub[p]<i:
            yield from live[p]


def score(c, words, head=False):
    return len(words & (c.head if head else c.base)) + 3*len(words & c.title)


def ordering(scored):
    return sorted(scored,key=lambda z:(-z[0],z[1].state!='selected',z[1].p))


def rank(rows):
    return {(c.p,c.n):idx for idx,(_,c) in enumerate(rows,1) if c.state=='selected'}


def logged(h):
    return h['id'],h['name'],h['state'],h.get('version'),h['score']


def calculated(z):
    s,c=z
    return c.p,c.n,c.state,c.version,s


# All modes except 'actual' are hypothetical six-result lists, scored from
# the same corpus at the time of the recorded request, with no future imports.
modes = ('actual','selected','helpers','statement','query_first','mixed_query','split')
exposure = defaultdict(list)
audit = []
slot = Counter()
for e in queries:
    t, = e['target_ids']
    q = terms(query_text[e['query_hash']])
    target_words=terms(spec[t]['statement'])
    wanted=q|target_words
    data = list(pool(e['i'],t))
    raw = ordering((s,c) for c in data if (s:=score(c,wanted)))
    top = raw[:len(e['hits'])]
    exact = [calculated(x) for x in top] == [logged(h) for h in e['hits']]
    approved = [(s,c) for s,c in raw if c.state=='selected']
    helpers = [(s,c) for s,c in approved if c.kind!='spec']
    clean = ordering((s,c) for c in data if c.state=='selected' and c.kind!='spec'
                     and (s:=score(c,wanted,True)))
    focus = sorted(clean,key=lambda x:(-score(x[1],q,True),-x[0],x[1].p))
    # True replay of the requested result prefix (no reliance on the unknown
    # requested limit after truncation). Unreproduced queries remain visible.
    by_kind=Counter((c.kind,c.state) for s,c in top)
    for j,(s,c) in enumerate(top,1):
        slot[c.kind+'_'+c.state]+=1
        if j<=6:
            slot['first6_'+c.kind+'_'+c.state]+=1
        if not score(c,q):
            slot['no_query_word']+=1
            if j<=6:
                slot['first6_no_query_word']+=1
    audit.append(dict(event=e['event_id'],target=t,agent=e['agent_id'],results=len(top),
                      identical=int(exact),query_terms=len(q),new_terms=len(q-target_words),
                      only_target=sum(score(c,q)==0 for s,c in top),
                      aux=by_kind['aux','selected'],library=by_kind['library','selected'],
                      available=sum(c.state=='selected' for c in data),
                      selected_helpers=sum(c.state=='selected' and c.kind!='spec' for c in data)))
    if not exact:
        continue
    mixed = sorted(raw, key=lambda x:(-score(x[1],q),-x[0],x[1].state!='selected',x[1].p))
    # Fixed six slots: keep first three original hits, choose three different
    # verified helpers with query terms first, then backfill from original order.
    split = top[:3]
    for z in focus+raw:
        if len(split)==6:
            break
        if z[1] not in [x[1] for x in split]:
            split.append(z)
    ranks={m:rank(items[:6]) for m,items in zip(modes,[top,approved,helpers,clean,focus,mixed,split],strict=True)}
    ranks['all']=rank(top)
    exposure[t,e['thread_id']].append((e['i'],ranks))
assert all(row['identical'] for row in audit), Counter(row['identical'] for row in audit)
save_csv('recall-events.csv',audit)

def window(t,p,thread,limit):
    return [rr for i,rr in exposure[t,thread] if pub[p]<i<limit]


def metrics(group):
    available=[r for r in group if r['available']]
    observed=[r for r in group if r['calls']]
    count=lambda data:dict(examples=len(data),targets=len({r['target'] for r in data}),
                            names=len({(r['provider'],r['name']) for r in data}))
    return dict(total=count(group),available=count(available),queried=count(observed),
                **{m:count([r for r in observed if r[m]]) for m in (*modes,'all','provider_hit','library_read')})


def rate(t,p,n,thread,limit):
    eligible=window(t,p,thread,limit)
    rr={k:min((x[k][p,n] for x in eligible if (p,n) in x[k]),default=0) for k in (*modes,'all')}
    broad=any(any(prov==p for prov,_ in r['all']) for r in eligible)
    read=any(e['provider']==p and e['version']==versions[p] and e['thread_id']==thread and
             e['target_ids']==[t] and pub[p]<e['i']<limit for e in reads)
    return dict(available=int(pub[p]<limit),calls=len(eligible),provider_hit=int(broad),
                library_read=int(read),**rr)


def actual_names():
    data=[]
    for row in rows('abstraction.csv'):
        p,n=row['provider'],row['name']
        for t in filter(None,row['consumer_ids'].split('|')):
            job=submitted[t]
            record=rate(t,p,n,job['thread_id'],job['i'])
            assert record['available']==int(t in row['later_consumer_ids'].split('|'))
            data.append(dict(target=t,provider=p,name=n,kind=row['provider_kind'],
                             direct=int(t in row['direct_consumer_ids'].split('|')),
                             consumers=int(row['consumer_count']),**record))
    save_csv('recall-pairs.csv',data)
    groups=dict(all=data, contract=[r for r in data if r['kind']=='contract'],
                library=[r for r in data if r['kind']=='library'],
                shared=[r for r in data if r['consumers']>=2],
                single=[r for r in data if r['consumers']==1])
    return {k:metrics(v) for k,v in groups.items()},data


def rank_cases():
    variants = []
    for r in rows('local-priority.csv'):
        t,p,m,n = r['target'],r['source'],r['name'],r['source_name']
        e=actions[r['first_local_event']]
        assert pub[p]<e['i']
        text=next(txt for name,txt in declarations(sel[t]['aux']) if name==m)
        fragment=statement(text).split(':',1)[1]
        corpus=list(pool(e['i'],t))
        def position(words,helper=False):
            result=ordering((s,c) for c in corpus if (not helper or
                            (c.kind!='spec' and c.state=='selected')) and (s:=score(c,words)))
            return rank(result).get((p,n),0)
        words=terms(spec[t]['statement'])
        variants.append(dict(target=t,local=m,provider=p,name=n,
            spec_rank=position(words),goal_with_target_rank=position(words|terms(fragment)),
            goal_without_target_rank=position(terms(fragment)),
            goal_helpers_only_rank=position(words|terms(fragment),True),
            known_name_rank=position(words|terms(n)),
            **rate(t,p,n,e['thread_id'],e['i'])))
    save_csv('recall-seven.csv',variants)
    return dict(**metrics(variants),what_if_top6={
        k:sum(0<r[k]<=6 for r in variants) for k in variants[0] if k.endswith('_rank')})


def template_cases():
    data=[]
    for r in rows('template-evidence.csv'):
        p,n,t = r['source'],r['name'],r['target']
        e=actions[r['event']]
        kind=next(c.kind for c in live[p] if c.n==n)
        if kind=='spec':
            continue
        record=rate(t,p,n,e['thread_id'],e['i'])
        out=r['output']
        if out==spec[t]['name']:
            code=spec[t]['statement']
        else:
            code=next(txt for name,txt in declarations(sel[t]['aux']) if name==out)
        # Oracle: the final local statement was not necessarily available when querying.
        text=statement(code)
        assert ':' in text and out in text.split(':',1)[0], (t,out)
        q=terms(text.split(':',1)[1])
        wanted=q|terms(spec[t]['statement'])
        corpus=list(pool(e['i'],t))
        together=ordering((s,c) for c in corpus if (s:=score(c,wanted)))
        alone=ordering((s,c) for c in corpus if (s:=score(c,q)))
        prioritized=sorted(together,key=lambda x:(-score(x[1],q),-x[0],x[1].state!='selected',x[1].p))
        data.append(dict(target=t,provider=p,name=n,kind=kind,output=out,
                         oracle_with_target=rank(together).get((p,n),0),
                         oracle_alone=rank(alone).get((p,n),0),
                         oracle_priority=rank(prioritized).get((p,n),0),**record))
    save_csv('recall-templates.csv',data)
    report=metrics(data)
    for k in ('oracle_with_target','oracle_alone','oracle_priority'):
        hits=[r for r in data if r['calls'] and 0<r[k]<=6]
        report[k]=dict(examples=len(hits),targets=len({r['target'] for r in hits}))
    return report


def collection(group):
    return dict(len=len(group),mixed_gain=sum(not r['actual'] and bool(r['mixed_query']) for r in group),
                mixed_loss=sum(bool(r['actual']) and not r['mixed_query'] for r in group),targets=len({r['target'] for r in group}),
                already_hit=sum(bool(r['actual']) for r in group),
                query_first_hit=sum(bool(r['query_first']) for r in group),
                gained=sum(not r['actual'] and bool(r['query_first']) for r in group),
                lost=sum(bool(r['actual']) and not r['query_first'] for r in group))



@lru_cache(None)
def closure(t):
    deps=set(sel[t]['imports'])
    return deps.union(*(closure(p) for p in deps))


def spec_pairs():
    # Separate positive labels for named main theorems. As for helpers,
    # require that their provider was already published when a query ran.
    data = []
    names = Counter(c['name'] for c in spec.values())
    for t,job in submitted.items():
        words = tokens(sel[t]['aux']+'\n'+sel[t]['proof'])
        for p in sorted(closure(t)):
            n=spec[p]['name']
            if names[n]!=1 or n not in words or any(c.n==n for c in live[t]):
                continue
            data.append(dict(target=t,provider=p,name=n,
                             **rate(t,p,n,job['thread_id'],job['i'])))
    save_csv('recall-specs.csv',data)
    return metrics(data)


def stats(items):
    # Each pair must be covered by at least one actual query in the window.
    valid = [r for r in items if r['calls']]
    owners = sorted({submitted[r['target']]['agent_id'] for r in valid})
    return {k:collection([r for r in valid if submitted[r['target']]['agent_id']==k]) for k in owners}

def main():
    usage,pairs=actual_names()
    eligible=[r for r in pairs if r['calls']]
    lib_reads=sum(r['library_read'] for r in pairs if r['kind']=='library')
    report=dict(
        requests=len(queries),unique_queries=len(query_text),
        matching=sum(r['identical'] for r in audit),targets=len({r['target'] for r in audit}),
        length=Counter(r['results'] for r in audit),
        calls_no_new_terms=sum(not r['new_terms'] for r in audit),
        calls_with_repeat_provider=sum(len({h['id'] for h in e['hits']})<len(e['hits']) for e in queries),
        calls_no_library_hits=sum(not r['library'] for r in audit),slots=slot,
        total_slots=sum(len(e['hits']) for e in queries),
        first6_slots=sum(min(6,len(e['hits'])) for e in queries),
        handoff=dict(total=len(hints),hints=sum(len(e['hints']) for e in hints),
                     multi=sum(len(e['target_ids'])>1 for e in hints),
                     by_group=Counter(len(e['target_ids']) for e in hints)),
        library_reads=len(reads),library_pairs_read_before_submit=lib_reads,
        realized=usage,specs=spec_pairs(),template=template_cases(),seven=rank_cases(),
        paired=collection(eligible),by_submitter=stats(pairs))
    (HERE/'recall.json').write_text(json.dumps(report,indent=2,sort_keys=True)+'\n')
    print({k:v for k,v in report.items() if k not in ('realized','template','seven','specs')})
    for k,v in {**usage,'specs':report['specs'],'template':report['template'],'seven':report['seven']}.items():
        print(k,{x:y['examples'] for x,y in v.items() if isinstance(y,dict) and 'examples' in y})


if __name__=='__main__':
    main()

