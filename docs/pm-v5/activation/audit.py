"""Cross-check the archived native arms and the subsequent manual changes."""
from collections import Counter
from hashlib import sha256
import json
from statistics import median

import pilot as p
from supplement import merge, read

def indexed(rows):
    index={r['probe']:r for r in rows}
    assert len(index)==len(rows)
    return index

def diagnostics(native,probes):
    timeline=(p.ROOT/'log/timeline.jsonl').read_bytes()
    assert sha256(timeline).hexdigest()==json.loads((p.c.HERE/'assumptions.json').read_text())['timeline_sha256']
    ev=sorted((x for x in map(json.loads,timeline.splitlines()) if x['event_type'] in ('probe_queued','probe_finished')),key=lambda x:x['utc_ns'])
    requests=[e for e in ev if e['event_type']=='probe_queued' and e['probe_purpose'] in ('proof','helper')]
    finished={e['probe_id']:e for e in ev if e['event_type']=='probe_finished'}
    assert len(requests)==4270
    rows=[]
    for i,e in enumerate(requests):
        pid=e['probe_id']
        if pid not in native:continue
        r=native[pid]
        b=p.read_request(e)[1]
        assert probes[pid]['request_hash']==e['request_hash'] and probes[pid]['original_hash']==p.sha(b)
        if r['group']=='completed':
            assert r['O_code']=='theory' and finished[pid]['status']=='finished'
            continue
        assert r['O_code']=='error' and 'At command "context"' in r['O_detail']
        name=r['name']
        row=dict(target=r['target'],agent=e['agent_id'],probe=pid,name=name,
                 V=r['V_code'],next_named='',next_status='',gap_s='',single_line_change='',
                 old_line_hash='',new_line_hash='',next_request_hash='')
        rows.append(row)
        if not name or '|' in name:continue
        for nx in requests[i+1:]:
            if nx['thread_id']!=e['thread_id'] or nx['logical_target']!=e['logical_target']:continue
            if nx['utc_ns']<=finished[pid]['utc_ns']:continue
            body=p.read_request(nx)[1]
            if name not in set(p.c.ab.WORD.findall(body)):continue
            pairs=list(zip(b.splitlines(),body.splitlines()))
            delta=[(u,v) for u,v in pairs if u!=v]
            single=len(b.splitlines())==len(body.splitlines()) and len(delta)==1 and name in delta[0][0] and name in delta[0][1]
            row.update(next_named=nx['probe_id'],next_status=finished[nx['probe_id']]['status'],
                       gap_s=round((nx['utc_ns']-finished[pid]['utc_ns'])/1e9,3),single_line_change=int(single),
                       next_request_hash=nx['request_hash'])
            if single:row.update(old_line_hash=p.sha(delta[0][0]),new_line_hash=p.sha(delta[0][1]))
            break
    p.write('recoveries',rows)
    fixed=[r for r in rows if r['V']=='theory']
    assert len(rows)==9 and len(fixed)==2
    assert all(r['single_line_change'] and r['next_status']=='finished' for r in fixed)
    assert len({(r['old_line_hash'],r['new_line_hash']) for r in fixed})==1

def main():
    # Negative controls for the name-only failure mode.
    lemma='lemma a: "A" by simp\n'
    assert merge(lemma,lemma)[1]==['a']
    for other in (lemma+lemma,lemma.replace('"A"','"B"'),lemma.replace('simp','auto')):
        try:merge(lemma,other)
        except ValueError:continue
        raise AssertionError('unverified collision was removed')
    for file,digest in json.loads((p.HERE/'native.json').read_bytes())['hashes'].items():
        assert sha256((p.HERE/file).read_bytes()).hexdigest()==digest,file
    ns,ps={},{}
    for prefix in ('','merge-','whole-','delayed-'):
        ns[prefix]=indexed(read(prefix+'native'))
        ps[prefix]=indexed(read(prefix+'probes'))
        assert ns[prefix].keys()==ps[prefix].keys()
        for k,r in ns[prefix].items():
            assert all(r[f]==ps[prefix][k][f] for f in ('name','group','high','core','target','status'))
            if r['status']=='paired':
                assert r['S_code'] in ('theory','error','timeout')
                assert bool(r['V_code'])==(r['S_code']=='theory')
    native,probes=ns[''],ps['']
    diagnostics(native,probes)
    ok={i:r for i,r in native.items() if r['group']=='completed'}
    assert len({r['target'] for r in ok.values()})==len(ok)==34
    assert all('Undefined fact: "'+r['name']+'"' in r['D_detail'] for r in ok.values())
    assert {k for k,r in ok.items() if r['V_code']!='theory'}==set(ns['merge-'])
    for k,r in ns['merge-'].items():
        assert 'Duplicate ' in ok[k]['V_detail'] and r['V_code']=='theory'
        assert all(ps['merge-'][k][f]==probes[k][f] for f in ('source_hash','version','slice_hash','original_hash'))
    rows=[]
    for k,r in ok.items():
        m=ns['merge-'].get(k,r)
        s=float(m['S_seconds'])
        o=float(r['O_seconds'])
        v=float(m['V_seconds'])
        rows.append(dict(target=r['target'],probe=k,high=int(r['high']),core=int(r['core']),name=r['name'],
                         merged=ps['merge-'].get(k,{}).get('merged',''),original_s=o,load_s=s,
                         consumer_s=v,cold_pair_s=round(s+v,3),extra_s=round(s+v-o,3),
                         naive_success=int(r['V_code']=='theory'),adjusted_success=int(m['V_code']=='theory')))
    p.write('paired',rows)
    def stats(rows):
        return dict(n=len(rows),unmerged_pass=sum(x['naive_success'] for x in rows),
                    deduplicated_pass=sum(x['adjusted_success'] for x in rows),
                    cold_slower=sum(x['extra_s']>0 for x in rows),
                    medians={k:round(median(r[k] for r in rows),5)
                             for k in ['original_s','load_s','consumer_s','cold_pair_s','extra_s']})
    summary=dict(all=stats(rows),high=stats([r for r in rows if r['high']]),core=stats([r for r in rows if r['core']]))
    for prefix in ('whole-','delayed-'):
        rr=ns[prefix]
        summary[prefix[:-1]]=dict(n=len(rr),labels=sum(int(r['labels']) for r in ps[prefix].values()),
            statuses=dict(Counter('/'.join(r[a+'_code'] for a in 'ODSV') for r in rr.values())))
    timed={k for k,r in ns['delayed-'].items() if 'timeout' in (r[a+'_code'] for a in 'ODSV')}
    if timed:
        longer=indexed(read('delayed-long'))
        assert set(longer)==timed
        for k,r in longer.items():
            assert all(r[f]==ns['delayed-'][k][f] for f in ('target','group','name'))
    else:
        longer={}
    effective=ns['delayed-'] | longer
    summary['delayed']['rechecked']=len(longer)
    summary['delayed']['outcomes']=[]
    for k,r in effective.items():
        lead=float(ps['delayed-'][k]['lead_s'])
        cost=round(float(r['S_seconds'])+float(r['V_seconds']),3) if r['V_seconds'] else None
        summary['delayed']['outcomes'].append(dict(target=r['target'],probe=k,lead_s=lead,
            replay_s=cost,original=r['O_code'],activated=r['V_code'],
            cap_s=120 if k in longer else 32,within_window=cost is not None and cost<lead))
    (p.HERE/'paired.json').write_text(json.dumps(summary,indent=2)+'\n')
    print(summary)
if __name__=='__main__':
    main()
