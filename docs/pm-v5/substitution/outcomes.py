"""What could be switched, where did actual references appear, and did callers switch?
Only retrospection on a fixed successful selection. No retrieval or proof changes.
"""
import csv
from collections import Counter, defaultdict
import json
import hashlib
import citations as c
from local_drafts import units
from typed import envs

def load(name):
    with (c.HERE/(name+'.csv')).open() as f:
        return list(csv.DictReader(f))

def key(r):
    return r['target'],r['provider'],r['name']

def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()

def traces(rows):
    files={key(r):r for r in load('files')}
    assumes={key(r):r for r in load('assumptions')}
    for k,r in rows.items():
        kind=r['initial_scope']
        if kind=='no_probe_site':
            f=files[k]
            kind=('sender_chain' if int(f['sender_finished_before_offer']) else
                  'file' if int(f['file']) else 'other_finished_line' if int(f['same_line_finished']) else 'unknown')
        elif kind=='not_in_closure':
            kind='assumption' if k in assumes else 'no_binding'
        r['evidence']=kind
        r['assumption_match']=assumes[k]['match'] if k in assumes else ''
    assert len(files)==598 and len(assumes)==332

def aligned(sites,selected,submitted,published,events):
    # Search for actual earlier calls to a different, comparable helper in a
    # matching declaration. Require identical token stream except the name.
    dest=defaultdict(list)
    for (t,p,n),alts in sites.items():
        for other,alt in alts:
            dest[t].append((p,n,other,alt))
    spec={r['id']:r['statement'] for r in json.loads((c.ROOT/'task/benchmark.json').read_bytes())['contracts']}
    final={t:units(selected[t]['aux']+'\n'+spec[t]+'\n'+selected[t]['proof']) for t in dest}
    def tokens(text):
        return tuple(c.ab.TOKENS.findall(text))
    change=[]
    seen=set()
    aligned_pairs=set()
    compared=Counter()
    probed=set()
    for e in events:
        if e['event_type']!='probe_queued' or e['probe_purpose'] not in ('proof','helper'): continue
        t=e['logical_target']
        if t not in dest or e['utc_ns']>=submitted[t]['utc_ns']:continue
        compared['probes']+=1
        probed.add(t)
        _,body=c.read_request(e)
        names=set(c.ab.WORD.findall(body))
        check=[a for a in dest[t] if a[3] in names or a[1] in names]
        if not check: continue
        u=units(body)
        for name in sorted(u.keys() & final[t].keys()):
            before,after=u[name],final[t][name]
            if before.statement!=after.statement:continue
            a,b=tokens(before.proof),tokens(after.proof)
            for p,n,q,m in check:
                if n in b and (n in a or m in a) and list(c.references(after.proof,{n})):
                    aligned_pairs.add((t,p,n,q,m))
            if a==b or len(a)!=len(b):continue
            diff={(x,y) for x,y in zip(a,b) if x!=y}
            for p,n,q,m in check:
                if diff!={(m,n)} or not list(c.references(before.proof,{m})) or not list(c.references(after.proof,{n})): continue
                z=(t,p,n,q,m,name)
                if z in seen: continue
                seen.add(z)
                change.append(dict(target=t,caller=name,old=q,old_name=m,new=p,new_name=n,
                         new_is_later=int(published[p]>published[q]),probe=e['probe_id'],
                         same_thread=int(e['thread_id']==submitted[t]['thread_id']),
                         both_published=int(max(published[q],published[p])<e['utc_ns'])))
    compared.update(targets=len(probed), final_ref_alt=sum(map(len,sites.values())),
                    aligned_ref_alt=len(aligned_pairs),
                    aligned_refs=len({a[:3] for a in aligned_pairs}))
    return change,dict(compared)

def analyze():
    cohort,selected,contents,scopes,attached,submitted,pub,events=c.read()
    lemmas,env=envs(contents,scopes)
    declarations=load('typed-declarations')
    assert len(declarations)==len(lemmas)==2897
    eligible=set()
    for r in declarations:
        k=r['provider'],r['name']
        assert r['context_sha256']==digest(env[k]) and r['header_sha256']==digest(lemmas[k][0])
        if r['premises']!='':eligible.add(k)
    refs={key(r):r for r in load('citation-evidence')}
    traces(refs)
    assert len(refs)==1550 and sum(int(r['sites']) for r in refs.values())==2549
    probe_times={e['probe_id']:e['utc_ns'] for e in events if e['event_type']=='probe_queued'}
    catalog=defaultdict(set)
    for p,n in lemmas:catalog[n].add(p)
    alts=defaultdict(list)
    pairs=load('typed-pairs')
    later=[]
    for r in pairs:
        a,b=(r['provider'],r['name']),(r['other'],r['alternative'])
        alts[a].append((b,r['relation']))
        if pub[b[0]]>pub[a[0]]:
            later.append((a,b,r['relation']))
    matches=[]
    sites=defaultdict(set)
    def unambiguous(t,k):
        p,n=k
        return p in scopes[t] and catalog[n] & (scopes[t]|{t})=={p}
    for k,r in sorted(refs.items()):
        t,p,n=k
        flag=Counter()
        for (q,m),kind in alts[p,n]:
            if t==q or t in scopes[q] or m==n: continue
            if max(pub[q],pub[p])>=submitted[t]['utc_ns']: continue
            flag['published']=1
            if q not in scopes[t]:continue
            flag['scoped']=1
            unique=unambiguous(t,(q,m))
            newer=pub[q]>pub[p]
            available=r['first_probe'] and max(pub[p],pub[q])<probe_times[r['first_probe']]
            co=(t,q,m) in refs
            matches.append(dict(target=t,provider=p,name=n,other=q,alternative=m,relation=kind,
                                unique=int(unique),newer=int(newer),both_cited=int(co),
                                availability_before_first=int(available) if r['first_probe'] else '',
                                high=r['high'],core=r['core'],other_depends_on_source=int(p in scopes[q]),
                                sample=r['example']))
            if not unique:continue
            flag['unique']=1
            sites[k].add((q,m))
            if newer:
                flag['newer']=1
                if not co:flag['not_co_cited']=1
                flag['mutual' if kind=='mutual' else 'strict']=1
                if p not in scopes[q]:flag['independent_provider']=1
                if available:flag['before_first']=1
                if available and r['initial_scope']=='in_closure':flag['old_in_first']=1
        r.update(typed=int((p,n) in eligible),**{'alt_'+f:flag[f] for f in
            ['published','scoped','unique','newer','not_co_cited','mutual','strict','before_first','independent_provider','old_in_first']})
    c.write('opportunities',matches)
    # With at least one real reference and both names already in scope,
    # which member of a pair was written? Not a causal decision measurement.
    after=[]
    for a,b,rel in later:
        for t,job in sorted(submitted.items()):
            if not (pub[b[0]]<job['utc_ns'] and unambiguous(t,a) and unambiguous(t,b)):continue
            orig=(t,*a) in refs
            alt=(t,*b) in refs
            if not (orig or alt): continue
            prior=[u for u,p,n in refs if (p,n)==a and pub[p]<submitted[u]['utc_ns']<pub[b[0]]]
            after.append(dict(target=t,provider=a[0],name=a[1],other=b[0],alternative=b[1],
                              relation=rel,observed='both' if orig and alt else 'old' if orig else 'new',
                              old_cited_before='|'.join(sorted(prior)),high=int(t in cohort['groups']['high_probe'])))
            if alt:sites[t,*b].add(a)
    c.write('coexistence',after)
    replace,sample=aligned(sites,selected,submitted,pub,events)
    summary={'run':c.ROOT.name,'typed':len(eligible),'directed':len(pairs),
             'later':dict(Counter(row[2] for row in later)),
             'older_distinct':len({a for a,b,m in later}),'newer_distinct':len({b for a,b,m in later}),
             'strict_newer_distinct':len({b for a,b,m in later if m!='mutual'}),
             'switch_sample':sample,'switches':replace,'groups':{}}
    c.write('reference-paths',list(refs.values()))
    for tag,members in [('all',set(selected)),('high',set(cohort['groups']['high_probe'])),('core',set(cohort['groups']['both']))]:
        group=[r for r in refs.values() if r['target'] in members]
        ready=[r for r in group if r['pub_before_probe']=='1']
        records=[r for r in after if r['target'] in members]
        def count(items):
            return dict(refs=len(items),targets=len({r['target'] for r in items}),sites=sum(int(r['sites']) for r in items))
        data=dict(total=count(group),published=count([r for r in group if int(r['available'])]),
                  typed=count([r for r in group if r['typed']]),paths=dict(Counter(r['evidence'] for r in group)),
                  first_after_publish=count(ready),first_after_paths=dict(Counter(r['evidence'] for r in ready)),
                  first_after_find=sum(int(r['prior_calls'])>0 for r in ready),
                  first_after_named=sum(int(r['prior_name']) for r in ready),
                  pair_history=dict(Counter(r['observed'] for r in records)),
                  pair_history_with_prior=dict(Counter(r['observed'] for r in records if r['old_cited_before'])),
                  pair_history_strict=dict(Counter(r['observed'] for r in records if r['relation']!='mutual')))
        for f in group[0]:
            if f.startswith('alt_'):data[f]=count([r for r in group if r[f]])
        summary['groups'][tag]=data
    (c.HERE/'outcomes.json').write_text(json.dumps(summary,indent=2)+'\n')
    print('Matched switches:',replace)
    for tag,r in summary['groups'].items():print(tag,r['alt_newer'],r['alt_strict'],r['paths'])

if __name__=='__main__':
    analyze()
