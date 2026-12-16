"""Read-only experiment reports. Do not construct a Campaign to inspect a run."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
import json
from pathlib import Path
import shutil
import sqlite3

from regen.infrastructure.incremental_log import read_artifact


def rows(path, sql):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute(sql)]


def adjudicate(segments, exclusions, changed):
    """Offline only. Never refund physical wall time or actual billed usage."""
    by_id = {s['id']: dict(s) for s in segments}
    for key, decision in exclusions.items():
        seg = by_id[int(key)]
        if decision.get('disposition') not in ('excluded_infra_failure', 'pending_review'):
            raise ValueError('Unknown disposition')
        if not decision.get('evidence_ref') or not decision.get('reason'):
            raise ValueError('Missing exclusion evidence')
        if decision['disposition'] == 'excluded_infra_failure' and (not seg['ended_ms'] or seg['id'] in changed):
            raise ValueError('Cannot exclude unfinished or productive segment')
        seg.update(disposition=decision['disposition'], evidence_ref=decision['evidence_ref'],
                   exclusion_reason=decision['reason'])
    return list(by_id.values())


def dispatches(root):
    for r in rows(root/'budget.sqlite', 'SELECT * FROM operations ORDER BY rowid'):
        usage = json.loads(r['usage'] or r['observed_usage'] or '{}')
        yield dict(dispatch_id=r['id'], theory=r['theory'],
                   elapsed=r['elapsed'] if r['elapsed'] is not None else r['heartbeat']-r['started'],
                   waiting_checker=r['waiting_checker'] if r['usage'] else None,
                   settled=bool(r['usage']), unknown_usage=r.get('launch_state')=='interrupted_usage_unknown', note=r['note'], **usage)


def status(root):
    totals = defaultdict(Counter)
    for r in dispatches(root):
        d = totals[r['theory']]
        d.update(dispatches=1, pending=int(not r['settled'] and not r['unknown_usage']), unknown_usage=int(r['unknown_usage']), seconds=r['elapsed'],
                 waiting_checker=r['waiting_checker'] or 0)
        for k in ('input_tokens','cached_input_tokens','output_tokens'):
            d[k] += r.get(k, 0)
    theories = []
    for path in sorted(root.glob('theories/*/construction_state.json')):
        m = json.loads(path.read_text())
        key = m['theory_id']
        t = totals[key]
        theories.append(dict(theory=key, state=m['schedule_state'], specs=len(m['spec_status']),
                             green=list(m['spec_status'].values()).count('green'),
                             tokens=t['input_tokens']+t['output_tokens'], **t))
        job = m.get('pending_import')
        if job and 'result' in job:
            theories[-1]['pending_import'] = dict(provider=job['provider'], request_id=job['request_id'],
                                                   job_id=job['result']['job_id'])
    return dict(theories=theories,
                receipts_complete=not any(t.get('pending') or t.get('unknown_usage') for t in theories),
                free_bytes=shutil.disk_usage(root).free,
                observed_tokens=sum(t['tokens'] for t in theories),
                unknown_usage=sum(t.get('unknown_usage', 0) for t in theories),
                pending=sum(t.get('pending', 0) for t in theories),
                segments=rows(root/'budget.sqlite', 'SELECT * FROM segments ORDER BY id'))


def contributions(specs, helpers, pairs):
    """Reverse reachability eliminates disconnected helper-only subgraphs."""
    deps = defaultdict(set)
    users = defaultdict(set)
    for src, dst in pairs:
        deps[dst].add(src)
        users[src].add(dst)
    live = set(specs)
    todo = list(live)
    while todo:
        for src in deps[todo.pop()] - live:
            live.add(src)
            todo.append(src)
    return {h: (len(users[h]), len(users[h] & live)) for h in helpers}


def proof_tables(root):
    specs, helpers, active, proposed = set(), {}, set(), set()
    entries, progress = [], []
    from regen.analysis.proof_structure import measure
    for path in sorted(root.glob('theories/*/construction_state.json')):
        meta = json.loads(path.read_text())
        theory = meta['theory_id']
        proposed.update((theory,k) for k in meta['consumption_ledger']['helpers'])
        commits = sorted((path.parent/'acceptance'/'commits').glob('*.json'))
        for commit in commits:
            record = read_artifact(commit)
            ev = record['evidence']
            if record['event'] == 'document':
                progress.append(dict(theory=theory, entry=ev['committed_entry_id'],
                                     revision=ev['proof_revision_id'], **ev.get('experiment', {})))
        state = record['state']
        for node in state['graph']['nodes']:
            key = node['id']
            rev = meta['accepted_revisions'].get(key)
            if rev:
                active.add(rev)
                if node['role'] == 'contract':
                    specs.add(rev)
                else:
                    helpers[rev] = (theory, key)
            entries.append(dict(theory=theory, entry=key, role=node['role'], revision=rev,
                                **measure(state['proofs'].get(key, ''))))
    feedback = rows(root/'library.sqlite', 'SELECT * FROM consumption_feedback ORDER BY feedback_id')
    pairs = {(r['source_revision_id'], r['consumer_revision_id']) for r in feedback
             if r['kind']=='native_theorem_used' and r['source_revision_id'] in active and r['consumer_revision_id'] in active}
    counts = contributions(specs, helpers, pairs)
    accepted = {k: rev for rev,k in helpers.items()}
    helper_rows = []
    for t, h in sorted(proposed | set(accepted)):
        rev = accepted.get((t,h))
        all_users, effective = counts.get(rev, (0,0))
        helper_rows.append(dict(theory=t, helper=h, revision=rev, consumers=all_users,
                                effective_consumers=effective, reused=effective >= 2))
    return dict(entries=entries, helpers=helper_rows, feedback=feedback,
                reuse_edges=[dict(provider=a, consumer=b) for a,b in sorted(pairs)],
                progress=sorted(progress,key=lambda x:x.get('charged_elapsed_ms',-1)))


def export(root, out, exclusions=None):
    import fcntl
    with (root/'campaign.lock').open('r') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        report = status(root)
        tables = proof_tables(root)
        tables.update(theories=report['theories'], dispatches=list(dispatches(root)), segments=report['segments'],
                      turn_receipts=rows(root/'budget.sqlite','SELECT * FROM turn_receipts ORDER BY operation_id,turn_seq'))
        for name, query in dict(library_queries='SELECT * FROM retrieval_queries ORDER BY query_seq',
                retrieval_hits='SELECT * FROM retrieval_hits ORDER BY query_seq,rank',
                resource_usage="SELECT * FROM events WHERE kind='sample' ORDER BY seq",
                native_checks="SELECT * FROM events WHERE kind='native' ORDER BY seq",
                runtime_events="""SELECT * FROM events WHERE kind IN (
                    'import_stage','import_paused','import_finished','worker_transport','worker_retry_started',
                    'rpc_reply_lost','disk_level','storage_unavailable','storage_error') ORDER BY seq""",
                tool_calls="SELECT * FROM events WHERE kind='tool' ORDER BY seq",
                health='SELECT * FROM health ORDER BY segment_id').items():
            tables[name] = rows(root/'telemetry.sqlite', query)
        tables['independent_audits'] = [json.loads(p.read_text()) for p in sorted(root.glob('audits/*.json'))]
        tables['specs'] = [dict(segment=s['segment'], spec=key, **data)
                           for path in sorted(root.glob('snapshots/*/manifest.json'))
                           for s in [json.loads(path.read_text())] for key,data in s['specs'].items()]
        changed = {p.get('segment_id') for p in tables['progress']}
        tables['coordination'] = []
        for path in sorted((root/'management').glob('*.json')):
            event = json.loads(path.read_text())
            if event['kind'] in ('decision','published','retired'):
                changed.add(event.get('segment_id'))
            if event['kind'] in ('enqueue', 'dispatch', 'seal_stage', 'seal_stage_reused', 'published',
                                 'worker_stall_deferred', 'worker_stall_blocked', 'import_handoff_interrupted'):
                tables['coordination'].append(event)
        if exclusions:
            report['segments'] = tables['segments'] = adjudicate(tables['segments'], exclusions, changed)
        report['experiment'] = json.loads((root/'campaign.json').read_text())
        upgrade = root / 'upgrades' / 'upgrade-0001.json'
        if upgrade.is_file():
            report['compatible_upgrade'] = json.loads(upgrade.read_text())
        planning = root.parent/'plan'/'plan-summary.json'
        if planning.is_file():
            summary = json.loads(planning.read_text())
            if summary['plan_id'] == report['experiment']['identity']['plan']:
                report['planning'] = summary
        report['included_generation_ms'] = sum(max(0,s['cutoff_ms']-s['start_ms'])
            for s in report['segments'] if s['disposition']=='charged' and s['cutoff_ms'] is not None)
        report['included_receipt_tokens'] = sum(r['input_tokens']+r['output_tokens']
            for r in tables['turn_receipts'] if r['segment_id'] in {
                s['id'] for s in report['segments'] if s['disposition']=='charged'})
        report.pop('free_bytes')
        report['health'] = tables['health']
        out.mkdir(parents=True, exist_ok=False)
        for name, table in tables.items():
            with (out/(name+'.csv')).open('w', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=sorted({k for r in table for k in r}))
                writer.writeheader()
                writer.writerows(table)
        (out/'summary.json').write_text(json.dumps(report, indent=2, sort_keys=True))
        return report


def main(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument('action')
    parser.add_argument('root', type=Path)
    if argv[0]=='status':
        views = parser.add_mutually_exclusive_group()
        for view in ('theories','checkers','library','storage'):
            views.add_argument('--'+view, action='store_const', dest='view', const=view)
    if argv[0]=='audit-cutoff':
        parser.add_argument('--snapshot', required=True, type=Path)
        parser.add_argument('--dataset', required=True, type=Path)
    if argv[0]=='analyze':
        parser.add_argument('--output', required=True, type=Path)
        parser.add_argument('--dispositions', type=Path)
    args = parser.parse_args(argv)
    if args.action=='audit-cutoff':
        from regen.management.snapshots import audit
        from regen.preparation.checker_context import load_context
        from regen.checker._runtime_io import durable
        result = audit(args.root, args.snapshot, load_context(args.dataset))
        durable(args.root/'audits'/(result['snapshot_id']+'.json'),result)
    elif args.action=='analyze':
        result = export(args.root, args.output, json.loads(args.dispositions.read_text()) if args.dispositions else None)
    else:
        result = status(args.root)
        if args.view == 'checkers':
            result = rows(args.root/'telemetry.sqlite',
                          "SELECT * FROM events WHERE kind='sample' ORDER BY seq DESC LIMIT 1")
            for sample in result:
                sample['payload'] = json.loads(sample['payload'])
        elif args.view == 'theories':
            result = result['theories']
        elif args.view == 'library':
            result = dict(feedback=rows(args.root/'library.sqlite',
                'SELECT kind,count(*) AS events FROM consumption_feedback GROUP BY kind'),
                query_count=rows(args.root/'telemetry.sqlite',
                'SELECT count(*) AS n FROM retrieval_queries')[0]['n'])
        elif args.view == 'storage':
            import os
            from regen.management.storage import storage_paths, storage_pressure, storage_usage
            fs = os.statvfs(args.root)
            identity = json.loads((args.root/'campaign.json').read_text())['identity']
            devices = storage_usage(storage_paths(args.root, identity.get('environment')))
            for usage in devices.values():
                usage['pressure'] = storage_pressure(usage, identity['limits'])
            result = dict(free_bytes=result['free_bytes'], free_inodes=fs.f_favail,
                          devices=devices,
                          sqlite_bytes={p.name:p.stat().st_size for p in args.root.glob('*.sqlite*')})
    print(json.dumps(result, indent=2))
    return 2 if args.action == 'audit-cutoff' and result['build'] != 'green' else 0
