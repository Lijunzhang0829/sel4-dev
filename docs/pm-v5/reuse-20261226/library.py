"""Versioned retrieval witnesses for reuse-001. Python 3.10+, stdlib."""
import csv
import hashlib
import re
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT = HERE.parents[2] / 'reports/proofmason-refine-reuse-a6-auto-8h-20261226-001'

def digest(obj, suffix=''):
    return hashlib.sha256((json.dumps(obj, sort_keys=True, ensure_ascii=False) + suffix).encode()).hexdigest()


def uncomment(text):
    while True:
        text, count = re.subn(r"\(\*(?:(?!\(\*|\*\)).)*\*\)", " ", text, flags=re.S)
        if not count:
            return text


def tokens(text):
    return set(re.findall(r"[\w']+", uncomment(text)))


def declarations(text):
    return set(re.findall(r"(?m)^\s*(?:lemma|theorem|corollary|lemmas)\s+([\w']+)", uncomment(text)))


def verified_import(d):
    return d["choice"] == "import" and any(
        o["current"] and o["version_match"] and o["verification"] in ("passed", "verified")
        for o in d["outcomes"])


def save_csv(name, rows):
    with (HERE / name).open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def analyze(stage):
    def read(p):
        return json.loads((stage / p).read_bytes())
    sel = read('work/state/refine/selected.json')
    details = read('analysis/snapshot.json')['details']
    final = details['final']
    names = {v['id']: v['name'] for v in read('task/benchmark.json')['contracts']}
    assert set(sel) == set(final) == set(names)
    assert all(digest(v) == final[t]['version'] for t, v in sel.items())
    libs = {'Library_' + digest(lib): lib for v in sel.values() for lib in v.get('libraries', [])}
    versions = {p: digest(v, '\n') for p, v in sel.items()} | {p: p[8:] for p in libs}
    declared = {p: declarations(item['aux']) for p, item in (sel | libs).items()}
    text = {t: tokens(v['aux']) | tokens(v['proof']) for t, v in sel.items()}
    jobs, pubs, edges, raw = {}, {}, {}, {}
    index = defaultdict(list)
    seen = set()
    with (stage/'log/timeline.jsonl').open() as f:
        for i, e in enumerate(map(json.loads, f)):
            k = e['event_type']
            e['i'] = i
            assert e['event_id'] not in seen
            seen.add(e['event_id'])
            if k == 'helper_decision':
                raw[e['event_id']] = e
            if k == 'job_submitted':
                jobs[e['job_id']] = e
            if k == 'selection_committed':
                assert not e['removed'] and not e['replaced']
                for t in e['added']:
                    assert final[t]['run'] == e['native_run_id'] and final[t]['job'] == e['job_id']
                    assert e['versions'][t] == digest(sel[t])
                    pubs[t] = e
                    deps = set(sel[t]['imports']) | {'Library_'+digest(lib) for lib in sel[t].get('libraries',[])}
                    assert e['direct_dependencies'][t] == {p: versions[p] for p in deps}
                    for p in deps:
                        edges[t,p] = ('contract' if p in sel else
                                      'published' if p in e['previously_published'] else 'first_batch')
                        if p in libs:
                            pubs.setdefault(p,e)
            if k in ('worker_handoff','library_read','retrieved'):
                hits = ([dict(id=e['provider'],version=e['version'])] if k=='library_read'
                        else e.get('hits',e.get('hints',[])))
                for h in hits:
                    p = h['id']
                    if h.get('version') and h['version'] == versions.get(p):
                        index[e['thread_id'],p].append((e,h.get('name')))
    assert len(edges)==703 and set(raw)=={d['event_id'] for d in details['decisions']}
    evidence, all_sources = defaultdict(list), defaultdict(set)
    for d in details['decisions']:
        if d['superseded'] or not verified_import(d):
            continue
        t,p = d['target'],d['provider']
        job = jobs[final[t]['job']]
        dec = raw[d['event_id']]
        assert d['version']==versions[p] and (t,p) in edges
        assert job['thread_id']==dec['thread_id'] and job['attempt_id']==dec['attempt_id']
        assert dec['i'] < job['i'] < pubs[t]['i']
        all_sources[t,p].update(d['sources'])
        if 'library_retrieval' in d['sources']:
            evidence[t,p].append(d)
    assert len(evidence)==489 and len(all_sources)==550
    used = defaultdict(list)
    for t,p in edges:
        used[final[t]['submit_thread'],p].append(t)
    rows, traces = [], []
    channels = ('retrieved','library_read','worker_handoff')
    ranks = ['same_attempt','different_attempt','no_attempt','other_name','other_target']
    for (t,p),kind in sorted(edges.items()):
        actor = final[t]['submit_thread']
        job = jobs[final[t]['job']]
        ds = evidence.get((t,p),[])
        body_names = text[t] & (declared[p] | ({names[p]} if p in names else set()))
        exposures = [(e,n) for e,n in index[actor,p] if e['i'] < job['i']]
        same = [(e,n) for e,n in exposures if t in e['target_ids']]
        # Keep the archived name rule when relaxing the attempt ID. A handoff
        # may identify a provider only; this does not count as a named hit.
        buckets = defaultdict(list)
        for d in ds:
            dec = raw[d['event_id']]
            for e,n in exposures:
                if e['i'] >= dec['i']:
                    continue
                if t not in e['target_ids']:
                    code = 'other_target'
                elif n and d['name'] and n!=d['name']:
                    code = 'other_name'
                elif not e.get('attempt_id'):
                    code = 'no_attempt'
                elif e['attempt_id']==dec['attempt_id']:
                    code = 'same_attempt'
                else:
                    code = 'different_attempt'
                buckets[code].append((d,e,n))
        strict = any(set(d['observed']) & set(channels) for d in ds)
        assert strict == bool(buckets['same_attempt'])
        bucket = next((r for r in ranks if buckets[r]),'unseen' if ds else 'unclaimed')
        previous = [u for u in used[actor,p] if pubs[u]['i']<job['i']]
        row = dict(target=t,provider=p,kind=kind,actor=job['agent_id'],publisher=jobs[pubs[p]['job_id']]['agent_id'],
                   before_submit=int(pubs[p]['i']<job['i']),
                   submit=job['event_id'],accept=pubs[t]['event_id'],provider_accept=pubs[p]['event_id'],
                   declared_sources='+'.join(sorted(all_sources.get((t,p),()))),scope=bucket,
                   other_target_ids=' '.join(sorted({u for d,e,n in buckets['other_target'] for u in e['target_ids']})),
                   different_attempt=int(bool(buckets['different_attempt'])),
                   no_attempt=int(bool(buckets['no_attempt'])),
                   name_in_text=int(any(d['name'] in body_names for d in ds)),
                   observed_names=' '.join(sorted(body_names)),aux_name=int(bool(declared[p] & text[t])),
                   match_aux_find=int(any(e['event_type']=='retrieved' and n in declared[p] & text[t] for e,n in same)),
                   earlier_imports=' '.join(sorted(previous)),
                   previously_authored=int(jobs[pubs[p]['job_id']]['thread_id']==actor and pubs[p]['i']<job['i']))
        for k in channels:
            row[k]=int(any(e['event_type']==k for e,n in same))
        for k in ranks[:3]:
            own = buckets[k]
            for channel in channels:
                choices = [(d,e,n) for d,e,n in own if e['event_type']==channel]
                if not choices:
                    continue
                # One witness per edge, scope and channel. Favor a named match.
                d,e,n = max(choices,key=lambda z:(bool(z[2] and z[2] in body_names),z[0]['name'] in body_names,z[1]['i']))
                dec=raw[d['event_id']]
                traces.append(dict(target=t,provider=p,actor=row['actor'],scope=k,channel=channel,
                    primary=int(k==bucket),explicit_hit_name=n or '',decision_name=d['name'] or '',
                    explicit_name_in_text=int(bool(n and n in body_names)),
                    decision_name_in_text=int(d['name'] in body_names),hint_targets=len(e['target_ids']),
                    exposure_attempt=e['attempt_id'] or '',final_attempt=d['attempt_id'],
                    exposure_event=e['event_id'],decision_event=d['event_id'],submit_event=job['event_id'],
                    accept_event=pubs[t]['event_id'],version=versions[p],
                    from_exposure_to_decision_s=round((dec['utc_ns']-e['utc_ns'])/1e9,2)))
        linked = [v for k in ranks[:3] for v in buckets[k]]
        ch = {e['event_type'] for d,e,n in linked}
        row.update(
            matched_channels='+'.join(sorted(ch)),
            hit_and_name=int(any(e['event_type']=='retrieved' and n and n==d['name'] and n in body_names for d,e,n in linked)),
            hit_aux_and_name=int(any(e['event_type']=='retrieved' and n and n==d['name'] and n in body_names & declared[p] for d,e,n in linked)),
            handoff_only=int(ch=={'worker_handoff'}),
            multi_target_handoff_only=int(ch=={'worker_handoff'} and all(len(e['target_ids'])>1 for d,e,n in linked)),
            unnamed_handoff_only=int(ch=={'worker_handoff'} and all(not n for d,e,n in linked)))
        rows.append(row)
    def summary(group):
        core = [r for r in group if r['scope'] in ranks[:3]]
        return dict(edges=len(group),targets=len({r['target'] for r in group}),
            scopes=Counter(r['scope'] for r in group),
            traced=len(core),traced_targets=len({r['target'] for r in core}),
            complete_attempt_targets=len({r['target'] for r in core if r['scope']!='no_attempt'}),
            matched_channels=Counter(r['matched_channels'] for r in core),
            trace_flags={k:sum(r[k] for r in core) for k in
                         ('hit_and_name','hit_aux_and_name','handoff_only','multi_target_handoff_only','unnamed_handoff_only')},
            find_any_before_submit=sum(r['retrieved'] for r in group),
            read_any_before_submit=sum(r['library_read'] for r in group),
            handoff_any_before_submit=sum(r['worker_handoff'] for r in group),
            exposure_any_before_submit=sum(any(r[k] for k in channels) for r in group),
            named_aux_in_target=sum(r['aux_name'] for r in group),
            named_aux_find_match=sum(r['match_aux_find'] for r in group),
            earlier_import=sum(bool(r['earlier_imports']) for r in group))
    claim = [r for r in rows if r['scope']!='unclaimed']
    report = dict(all=summary(rows),claimed=summary(claim),by_kind={kind:summary([r for r in claim if r['kind']==kind])
                   for kind in ['contract','published']},by_channel={})
    for k in ranks[:3]:
        relevant = [v for v in traces if v['primary'] and v['scope']==k]
        report['by_channel'][k] = dict(channels=Counter(v['channel'] for v in relevant),
            explicit_name=len({(v['target'],v['provider']) for v in relevant if v['explicit_name_in_text']}),
            name_in_final=len({(v['target'],v['provider']) for v in relevant if v['decision_name_in_text']}))
    assert report['claimed']['scopes']['same_attempt']==77
    save_csv('library-edges.csv',rows)
    save_csv('library-traces.csv',traces)
    (HERE/'library.json').write_text(json.dumps(report,indent=2,sort_keys=True)+'\n')
    return report


if __name__=='__main__':
    print(analyze(Path(sys.argv[1]) if len(sys.argv)>1 else DEFAULT))

