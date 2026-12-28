"""Join evidence across the three audits. Run after local.py, library.py and exchange.py."""
from collections import Counter, defaultdict
import csv
import hashlib
import json
import re
from library import HERE, DEFAULT, digest, save_csv, uncomment


def csv_rows(name):
    with (HERE / name).open() as f:
        return list(csv.DictReader(f))


def read(path):
    return json.loads((DEFAULT / path).read_bytes())


def summarize(rows, keys):
    return {k: dict(Counter(r[k] for r in rows)) for k in keys}


selected = read('work/state/refine/selected.json')
snapshot = read('analysis/snapshot.json')['details']
versions = {p: digest(v, '\n') for p, v in selected.items()}
versions.update({'Library_' + digest(lib): digest(lib)
                 for v in selected.values() for lib in v.get('libraries', [])})
events, first, exposure, jobs, published = {}, {}, defaultdict(list), {}, {}
with (DEFAULT / 'log/timeline.jsonl').open() as log:
    for i, e in enumerate(map(json.loads, log)):
        kind = e['event_type']
        e['i'] = i
        if kind == 'selection_committed':
            for p in e['added']:
                published[p] = e
                for lib in selected[p].get('libraries', []):
                    published.setdefault('Library_' + digest(lib), e)
        if kind == 'job_submitted':
            jobs[e['job_id']] = e
        if kind == 'helper_decision':
            events[e['event_id']] = e
            if e['choice'] == 'local':
                first.setdefault((e['target_ids'][0], e['name']), e)
        if kind in ('retrieved', 'library_read', 'worker_handoff'):
            hits = ([dict(id=e['provider'], version=e['version'])] if kind == 'library_read'
                    else e.get('hits', e.get('hints', [])))
            for h in hits:
                if h.get('version') and h['version'] == versions.get(h['id']):
                    for t in e['target_ids']:
                        exposure[e['thread_id'], t, h['id']].append((e, h.get('name')))


def prior(dec, t, providers, name):
    return [(e, n) for p in set(providers) for e, n in exposure[dec['thread_id'], t, p]
            if e['i'] < dec['i'] and (not n or n == name)]


current = [d for d in snapshot['decisions'] if not d['superseded']
           and any(o['current'] for o in d['outcomes']) and d['choice'] in ('local', 'template')]
source_decisions = defaultdict(list)
templates = []
for d, row in zip(current, csv_rows('local-decisions.csv'), strict=True):
    assert all((d[key] or '') == row[key] for key in ('target', 'provider', 'name', 'choice'))
    if d['choice'] != 'template' or not row['source']:
        continue
    t, p, source, n = d['target'], d['provider'], row['source'], d['name']
    dec = events[d['event_id']]
    source_decisions[t, source, n].append(dec)
    if (row['source_before_submit'] != 'True' or row['different_statement'] != 'True'
            or float(row['score']) < .70):
        continue
    found = prior(dec, t, (p, source), n)
    templates.append(dict(target=t, output=row['match_name'], provider=p, source=source, name=n,
        score=row['score'], identical_proof=row['identical_proof'], reason=d['reason'],
        in_closure=row['source_imported'], declared_version=('match' if d['version']==versions[p]
            else 'different' if d['version'] else 'missing'),
        prior_accept=int(published[source]['i'] < dec['i']),
        named_find=int(any(e['event_type']=='retrieved' and h==n for e, h in found)),
        library_read=int(any(e['event_type']=='library_read' for e,h in found)),
        earlier_publisher=jobs[published[source]['job_id']]['agent_id'], agent=d['agent_id'],
        event=d['event_id']))
save_csv('template-evidence.csv', templates)

duplicates = []
for r in csv_rows('local-duplicate.csv'):
    if ('local' not in r['decisions'] or r['same_header'] != 'True' or r['cycle'] != 'False'
            or r['same_proof'] != 'True' or r['in_scope'] != 'True'):
        continue
    t, n, p, m = (r[k] for k in ('target', 'name', 'earlier', 'earlier_name'))
    dec = first[t, n]
    old = published[p]
    tmpl = source_decisions[t, p, m]
    names = re.findall(r"[\w']+", uncomment(selected[t]['aux']+'\n'+selected[t]['proof']))
    found = prior(dec, t, [p], m)
    duplicates.append(dict(target=t, name=n, source=p, source_name=m, tokens=r['proof_tokens'],
        dependency='direct' if p in published[t]['direct_dependencies'][t] else 'transitive',
        template_reason='+'.join(sorted({d['reason'] for d in tmpl})) or 'none',
        seconds_to_first_local=round((dec['utc_ns']-old['utc_ns'])/1e9, 2),
        same_thread=int(jobs[old['job_id']]['thread_id']==dec['thread_id']),
        named_find=int(any(e['event_type']=='retrieved' and h==m for e,h in found)),
        library_read=int(any(e['event_type']=='library_read' for e,h in found)),
        local_occurrences=names.count(n), original_occurrences=names.count(m),
        first_local_event=dec['event_id'], published_event=old['event_id']))
save_csv('local-priority.csv', duplicates)

# Count overlaps once per consumer and provider, even for multi-source declarations.
edges = {(r['target'], r['provider']): r for r in csv_rows('library-edges.csv')}
messages = {(r['consumer'], r['provider']) for r in csv_rows('exchange_edges.csv') if r['matched']=='1'}
library = {k for k,r in edges.items() if r['scope'] in ('same_attempt','different_attempt')}
active = {k for k in library if edges[k]['handoff_only']=='0'}
assert len(templates)==88 and len(duplicates)==7 and len(library)==171 and len(messages)==16
assert all('direct_message' in edges[k]['declared_sources'] for k in messages)
report = dict(
    library_attempt_known=len(library), active=len(active), message=len(messages),
    overlap=len(library & messages), active_overlap=len(active & messages),
    union=len(library | messages), union_targets=len({k[0] for k in library | messages}),
    active_union=len(active | messages), active_union_targets=len({k[0] for k in active | messages}),
    priority=summarize(duplicates, ('dependency','template_reason','same_thread','named_find','library_read')),
    templates=summarize(templates, ('declared_version','prior_accept','named_find','library_read','in_closure','reason')),
    templates_find_or_read=sum(r['named_find'] or r['library_read'] for r in templates),
    templates_across_role=sum(r['agent']!=r['earlier_publisher'] for r in templates),
    template_out_of_scope=Counter(r['reason'] for r in templates if r['in_closure']=='False'))

# Restrict to the witnessed whole-file transfers. Cross-check their original
# bytes against the selected proof as well as the receipts in exchange.py.
files = {(r['target'],r['sha_prefix']): r for r in csv_rows('exchange_files.csv')}
batches = []
for t, receipts in [('c0061','gamma/zreceipts'), ('c0080','main/r80')]:
    work = (DEFAULT/'work').resolve()
    logged = {d['name'] for d in current if d['target']==t and d['choice']=='template' and d['provider']=='-'}
    names, captured, earlier = set(), set(), set()
    for line in (work/receipts).read_text().splitlines():
        path = (work/line.split()[0]).resolve()
        assert path.is_relative_to(work)
        data = path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()[:12]
        declared = set(re.findall(r"^(?:lemma|lemmas|abbreviation|definition)\s+([\w']+)", data.decode(), re.M))
        names |= declared
        found = files.get((t, sha))
        if found:
            src = selected[t]
            assert data.decode().strip() in src['aux'] or any(data.decode().strip() in lib['aux'] for lib in src.get('libraries', []))
            captured |= declared
            if found['same_attempt']=='False':
                earlier |= declared
        batches.append(dict(target=t, sha_prefix=sha, names=len(declared),
                            matched_content=found['content'] if found else '',
                            same_attempt=found['same_attempt'] if found else ''))
    assert logged == names
    report[t] = dict(logged=len(names), whole_file_names=len(captured), earlier_only_file_names=len(earlier))
save_csv('batch-files.csv',batches)

(HERE/'joint.json').write_text(json.dumps(report, indent=2, sort_keys=True)+'\n')
print(report)

