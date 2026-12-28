"""How many query-first hits precede the first observed use in a submitted agent's drafts?"""
from collections import Counter
from unittest.mock import patch
import sys
import json
import csv
import citations as c
import library
with patch.object(library,"save_csv",lambda *a:None):
    import library_recall as ar


def analyze():
    rows=[]
    files={}
    with (c.HERE/'files.csv').open() as f:
        for r in csv.DictReader(f):
            files[r['target'],r['provider'],r['name']]=r
    with (c.ROOT/'log/timeline.jsonl').open() as f:
        indices={e['probe_id']:i for i,e in enumerate(map(json.loads,f)) if e['event_type']=='probe_queued'}
    with (c.HERE/'citation-evidence.csv').open() as f:
        for r in csv.DictReader(f):
            t,p,n=r['target'],r['provider'],r['name']
            sub=ar.submitted[t]
            window=[(i,h) for i,h in ar.exposure[t,sub['thread_id']] if ar.pub[p]<i<sub['i']]
            assert len(window)==int(r['before_submit_calls'])
            first=indices.get(r['first_probe'])
            pre=[(i,h) for i,h in window if first is not None and i<first]
            if first is not None:
                assert int(ar.pub[p]<first)==int(r['pub_before_probe'])
                assert len(pre)==int(r['prior_calls'])
            rec=dict(target=t,provider=p,name=n,high=r['high'],core=r['core'],available=r['available'],
                     first_probe=r['first_probe'],published_by_first=r['pub_before_probe'],
                     calls=len(window),prior_calls=len(pre),closure=r['initial_scope'],assumed=r['earlier_context_assumption'],
                     prior_read=r['prior_read'] if first else '',file=files.get((t,p,n),{}).get('file',''))
            for label,method in [('as_logged','all'),('logged6','actual'),('current6','mixed_query')]:
                matches=[i for i,h in window if (p,n) in h[method]]
                state=('no_hit' if not matches else 'no_owner_draft' if first is None
                        else 'before' if matches[0]<first else 'only_later')
                rec[label]=state
            rows.append(rec)
    c.write('timing',rows)
    groups={}
    for tag in ['all','high','core']:
        group=[r for r in rows if tag=='all' or int(r[tag])]
        ready=[r for r in group if r['published_by_first']=='1']
        before=[r for r in ready if r['prior_calls']]
        missed=[r for r in ready if r['current6']!='before']
        groups[tag]=dict(total=len(group),eligible=sum(bool(r['calls']) for r in group),
            observable=sum(bool(r['first_probe']) for r in group),ready=len(ready),prior_calls=len(before),
            before_targets=len(set(r['target'] for r in before)),
            current6_targets=len(set(r['target'] for r in before if r['current6']=='before')),
            before_misses=dict(Counter('assumption' if r['assumed']=='1' else r['closure'] for r in missed)),
            **{k:dict(Counter(r[k] for r in group)) for k in ('as_logged','logged6','current6')})
    assert len(rows)==1550 and sum(r['current6']!='no_hit' for r in rows)==74
    print(groups)
    (c.HERE/'timing.json').write_text(json.dumps(groups,indent=2)+'\n')


if __name__=='__main__':
    analyze()
