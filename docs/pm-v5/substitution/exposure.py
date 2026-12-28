"""Cross-goal exposure in visible tool outputs only. Do not export any session text."""
from collections import Counter,defaultdict
from datetime import datetime
from pathlib import Path
import json,re
import citations as c
from outcomes import load,key,digest
from typed import records


def ns(row):
    return round(datetime.fromisoformat(row["timestamp"].replace("Z","+00:00")).timestamp()*1e9)


def outputs(threads,compactions):
    sessions=Path((c.ROOT/'home-location').read_text().strip())/'.codex/sessions'
    for tid in sorted(threads):
        assert re.fullmatch(r'[a-f0-9-]+',tid)
        file,=sessions.glob(f'*/*/*/*-{tid}.jsonl')
        with file.open() as data:
            meta=json.loads(next(data))
            assert meta['type']=='session_meta' and meta['payload']['id']==tid
            start=ns(meta)
            calls={}
            for line in data:
                if '"compacted"' in line:
                    rec=json.loads(line)
                    if rec['type']=='compacted' and ns(rec)>=start:
                        compactions[tid].append(ns(rec))
                if '"custom_tool_call' not in line:continue
                row=json.loads(line)
                if row['type']!='response_item' or ns(row)<start:continue
                p=row['payload']
                if p['type']=='custom_tool_call' and p['name'] in ('exec','wait'):
                    calls[p['call_id']]=set(re.findall(r'\bpm\s+show\s+(c\d{4})\b',p.get('input','')))
                elif p['type']=='custom_tool_call_output' and p['call_id'] in calls:
                    if isinstance(p['output'],str):
                        yield tid,ns(row),digest(p['call_id']),p['output'],calls[p['call_id']]
                        continue
                    for item in p['output']:
                        if item['type']=='input_text':
                            yield tid,ns(row),digest(p['call_id']),item['text'],calls[p['call_id']]


def main():
    _,sel,contents,scopes,attached,sub,pub,events=c.read()
    lm,_=records(contents)
    normalized={k:c.normalize(v[0]) for k,v in lm.items()}
    header_count=Counter(normalized.values())
    trace=load('timing')
    duplicates=[row for row in load('local_evidence') if row['local_decision']=='1']
    allowed={n for _,_,n in (key(x) for x in trace)} | {r['source'] for r in duplicates}
    starts={e['probe_id']:e['utc_ns'] for e in events if e['event_type']=='probe_queued'}
    snippets=defaultdict(list)
    hits=defaultdict(list)
    for e in events:
        if e['event_type']=='retrieved':
            for h in e['hits']:
                if h['state']=='selected':
                    hits[e['thread_id'],h['id'],h['name']].append((e['utc_ns'],e['target_ids'][0]))
    count=0
    compactions=defaultdict(list)
    for thread,stamp,call,body,shows in outputs({job['thread_id'] for job in sub.values()},compactions):
        count+=1
        text=c.normalize(body)
        # Literal display of a full named declaration. Leave JSON escapes
        # untouched, so encoded snippets can be missed.
        for found in set(re.findall(r'\blemma\s+([\w\x27]+)',text))&allowed:
            snippets[thread,found].append((stamp,call,text,shows))
    def measure(t,p,n,tid,limit):
        h=normalized[p,n]
        # Disallow ambiguous declaration text and require a header boundary.
        pattern=re.compile(re.escape(h)+r'(?=\s|$)')
        evidence=[(ts,call,text,shows) for ts,call,text,shows in snippets[tid,n] if header_count[h]==1
                  and pub[p]<ts<limit and pattern.search(text)]
        full=c.normalize(lm[p,n][1])
        proof=any(full in text for _,_,text,_ in evidence)
        show=any(p in shows for _,_,text,shows in evidence)
        search=[u for ts,u in hits[tid,p,n] if pub[p]<ts<limit]
        last=max((ts for ts,*_ in evidence),default=None)
        return dict(published=int(pub[p]<limit),
                        same_target_find=int(t in search),any_find=int(bool(search)),
                        other_targets='|'.join(sorted(set(search)-{t})),display=int(bool(evidence)),
                        includes_proof=int(proof),show_call=int(show),
                        since_last_s=round((limit-last)/1e9,3) if last else '',
                        compactions_since_last=sum(last<ts<limit for ts in compactions[tid]) if last else '',
                        call_hash=min(evidence)[1] if evidence else '',prior_s=round((limit-min(evidence)[0])/1e9,3) if evidence else '')
    out=[]
    for row in trace:
        t,p,n=key(row)
        tid=sub[t]['thread_id']
        limit=starts[row['first_probe']] if row['first_probe'] else sub[t]['utc_ns']
        measured=measure(t,p,n,tid,limit)
        assert measured['same_target_find']==(row['as_logged'] in ('before','no_owner_draft'))
        out.append(dict(target=t,provider=p,name=n,high=row['high'],core=row['core'],
                        limit='probe' if row['first_probe'] else 'submission',**measured))
    by_probe={e['probe_id']:e['thread_id'] for e in events if e['event_type']=='probe_queued'}
    checks=[]
    for r in duplicates:
        t,p,n=r['target'],r['provider'],r['source']
        probe=r['first_probe']
        for kind,thread,ts in [('first_probe',by_probe[probe],starts[probe]),('submission',sub[t]['thread_id'],sub[t]['utc_ns'])]:
            checks.append(dict(target=t,local=r['local'],provider=p,name=n,limit=kind,**measure(t,p,n,thread,ts)))
    c.write('duplicate-exposure',checks)
    c.write('exposure',out)
    stats={'outputs':count}
    for group in ['all','high','core','gamma_getcap_high']:
        base=[r for r in out if group=='all' or (r['high'] and int(r['high']) and r['name']=='gamma_getcap'
              if group=='gamma_getcap_high' else int(r[group]))]
        stats[group]={}
        for limit in ['probe','submission']:
            g=[r for r in base if r['limit']==limit and r['published']]
            stats[group][limit]=dict(refs=len(g),same_target_find=sum(r['same_target_find'] for r in g),
                   any_find=sum(r['any_find'] for r in g),display=sum(r['display'] for r in g),
                   includes_proof=sum(r['includes_proof'] for r in g),show_call=sum(r['show_call'] for r in g),
                   compacted=sum(bool(r['compactions_since_last']) for r in g),
                   display_no_find=sum(r['display'] and not r['any_find'] for r in g),
                   either=sum(r['display'] or r['any_find'] for r in g))
    (c.HERE/'exposure.json').write_text(json.dumps(stats,indent=2)+'\n')
    print(stats)

if __name__=='__main__':
    main()
