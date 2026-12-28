"""Check provenance and write compact repeatable CSVs for the local verification."""
import csv
import hashlib
import json
from pathlib import Path
import re
from statistics import median
import sys

from verify import HERE, RUN, H, SNAP, read, sha, write, block


def digest(data):
    return hashlib.sha256((json.dumps(data, ensure_ascii=False, sort_keys=True)+'\n').encode()).hexdigest()


def save(name, rows):
    with (HERE / name).open('w', newline='') as out:
        w = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator='\n')
        w.writeheader()
        w.writerows(rows)


def probe_summary(folder, candidates):
    events = read(folder/'results/probe.json')
    per_case = []
    modes = {'local':3,'use':3,'negative':1,'preload':1}
    for r in candidates:
        n = r['name']
        tests = [e for e in events if e['name']==n]
        for key, count in modes.items():
            assert sum(e['mode']==key for e in tests)==count
        assert len({e['context_hash'] for e in tests if e['mode']!='negative'})==1
        for e in tests:
            assert not e['step_cache']
            diag = folder/'results'/(n+'-'+str(e['order'])+'.log')
            assert sha(diag)==e['diagnostic_sha256']
            text = diag.read_text()
            assert 'PROBE_DONE '+e['run'] in text
            if e['mode']=='negative':
                assert 'Undefined fact: "'+r['source_name']+'"' in text
                assert e['status']=='error'
            else:
                assert e['resumed_segments']==int(e['mode']!='preload')
                if e['mode'] in ('fact','fact_fixed'):
                    assert 'Failed to apply initial proof method' in text and e['status']=='error'
                else:
                    assert e['status']=='finished' and 'PROBE_FINISHED' in text and e['exit']==0
        times = {mode:round(1000*median(e['seconds'] for e in tests if e['mode']==mode),1)
                 for mode in ('local','use','preload')}
        per_case.append(dict(target=r['target'], name=n, source=r['source_name'],
                             negative='undefined', warm_local_ms=times['local'], warm_use_ms=times['use'],
                             first_prefix_and_use_ms=times['preload'], successful_pairs=3))
    assert len(events)==59
    save('probe-cases.csv',per_case)
    save('probe-runs.csv',events)
    return {key:round(1000*median(e['seconds'] for e in events if e['mode']==key),1)
            for key in modes if key!='negative'}


def audit(probes, runs):
    state = RUN/'work'/H
    built = state/'built'
    data = read(state/'selected.json')
    build = read(built.resolve().parent/'manifest.json')
    assert build['inputs']==data and read(built.resolve().parent/'result.json')['status']=='passed'
    with (HERE/'local-priority.csv').open() as f:
        candidates = list(csv.DictReader(f))
    texts = {p.name:p.read_text() for p in built.glob('*.thy')}
    assert len(texts)==326
    for r in candidates:
        n, m = r['name'], r['source_name']
        # Look for clients of the local name and colliding source declarations.
        mentions = re.compile(r"(?<![\w'])"+re.escape(n)+r"(?![\w'])")
        assert [f for f,txt in texts.items() if mentions.search(txt)]==['Goal_'+r['target']+'.thy']
        defs = re.compile(r'(?m)^(?:lemma|lemmas|theorem|corollary)\s+'+re.escape(m)+r"(?![\w'])")
        src = r['source']
        origins = {f for f,txt in texts.items() if defs.search(txt)}
        expected = {(src if src.startswith('Library_') else 'Goal_'+src)+'.thy'}
        if m=='alpha_bitmap':
            expected.add('Goal_c0007.thy')
        assert origins==expected, (m,origins)
    # Verify the origin of the c0167 block without executing archived scripts.
    gamma = RUN/'work/gamma'
    graph = ''.join((gamma/p).read_text() for p in ('dvm','dgraph','dpath','dold','dchange'))
    graph = graph.replace('gd_', 'gj_').replace(r' \<and> valid_badges m \<and> mdb_chunked m','')
    assert graph==(gamma/'jgraph').read_text() and graph in data['c0167']['aux']
    for n in ('gj_unique','gj_path','gj_ancestor'):
        assert 'lemma '+n+':' in graph
    for prefix in ('b1315973','2bd9ceb6','0c886ec8','3b2636e9'):
        archived, = (state/'runs').glob(prefix+'*/manifest.json')
        original = read(archived)
        assert 'c0138' in original['inputs']['c0167']['imports']
        assert any(k.startswith('Library_7430155f5ffe') for k in original['files'])
    medians = probe_summary(probes,candidates)
    metadata = read(probes/'meta.json')
    assert metadata['selection']==sha(state/'selected.json')
    assert metadata['harness']==sha(RUN/'manifest.json')
    assert metadata['benchmark']==sha(RUN/'task/benchmark.json')
    assert metadata['heap']==read(state/'runs'/SNAP/'recovery.json')
    rows, combined_diff = [], []
    bitmap = metadata['cases']['c0180-delta_bitmapQ']
    change, = bitmap['changes']
    metadata['cases']['c0180-delta_bitmapQ-qualified'] = {
        'target':'c0180','changes':[dict(change,original='Goal_c0105.alpha_bitmap')]}
    import difflib
    for folder in runs:
        meta = read(folder/'meta.json')
        assert all(meta[k]==metadata[k] for k in meta if k!='cases')

        for key, case in read(folder/'inputs/cases.json').items():
            assert case==meta['cases'][key]==metadata['cases'][key]
            t = case['target']
            path = folder/'results'/key
            if not (path/'receipt.json').is_file():
                print('pending', key)
                continue
            result, manifest = read(path/'result.json'), read(path/'manifest.json')
            receipt = read(path/'receipt.json')
            sub = read(path/'submission.json')
            assert sub==read(folder/'inputs'/(key+'.json'))
            assert digest(sub)==result['submission_sha256']
            assert digest(manifest['files'])==result['source_sha256']
            files = manifest['files']
            root = 'Goal_'+t+'.thy'
            assert result['targets']==[t] and not result['allow_partial']
            assert 'quick_and_dirty=false' in manifest['command']
            assert t in result['loaded'] and t not in (result.get('heap_reused') or [])
            assert manifest['inputs']=={i:sub[i] if i in sub else data[i] for i in manifest['inputs']}
            assert all(sha(built/f)==v for f,v in files.items() if f not in ('ROOT',root))
            if t=='c0180':
                assert {'c0007','c0105'} <= set(manifest['inputs'])
            base = data[t]
            assert {**base, 'aux':sub[t]['aux']}==sub[t]
            assert base['aux'] in texts[root]
            new = texts[root].replace(base['aux'],sub[t]['aux'],1)
            assert hashlib.sha256(new.encode()).hexdigest()==files[root]
            changes = case['changes']
            rebuilt = base['aux']
            for c in changes:
                i,j = block(rebuilt,c['local'])
                rebuilt = rebuilt[:i]+rebuilt[j:]
                rebuilt, uses = re.subn(r"(?<![\w'])"+re.escape(c['local'])+r"(?![\w'])",
                                        c['original'],rebuilt)
                assert uses==c['uses'] and uses>0
            assert rebuilt==sub[t]['aux']
            if key.endswith(('-combined','-qualified')) and result['status']=='passed':
                combined_diff.extend(difflib.unified_diff(base['aux'].splitlines(),rebuilt.splitlines(),
                    'original/'+t+'/aux','reused/'+t+'/aux',n=2,lineterm=''))
            diag = path/'diagnostic.log'
            assert sha(diag)==receipt['diagnostics']
            log = diag.read_text()
            assert 'RESIDENT_START '+result['run'] in log and 'RESIDENT_END '+result['run'] in log
            if result['status']=='passed':
                assert receipt['exit']==result['request_returncode']==0
                assert 'HARNESS_COMPLETE' in log and not re.search(r'(?m)^\*\*\*',log)
            rows.append(dict(case=key,target=t,changes=len(changes),uses=sum(c['uses'] for c in changes),
                        status=result['status'],request_rc=result['request_returncode'],
                        dependencies=result['dependency_count'],reloads=len(result['loaded'])-1,
                        target_s=result['target_seconds'],request_s=result['seconds'],
                        aux_reduction_bytes=len(base['aux'].encode())-len(rebuilt.encode()),
                        aux_reduction_lines=len(base['aux'].splitlines())-len(rebuilt.splitlines()),
                        run=result['run'],source=result['source_sha256'],theory=files[root],log=sha(diag)))
            print(key,result['status'],result['target_seconds'])
    if len(rows)!=len(metadata['cases']):
        raise RuntimeError('Incomplete replays')
    assert {r['case'] for r in rows}==set(metadata['cases'])
    assert len({r['theory'] for r in rows})==len(rows)==13
    save('isabelle-runs.csv',rows)
    selected = [r for r in rows if r['changes'] and (r['changes']>1 or r['case'].endswith('-qualified'))]
    assert sum(r['changes'] for r in selected)==7
    info = {k:v for k,v in metadata.items() if k!='cases'}
    info.update(checks=len(rows), passed=sum(r['status']=='passed' for r in rows),
                local_uses=sum(r['uses'] for r in selected), probe_median_ms=medians,
                removed_bytes=sum(r['aux_reduction_bytes'] for r in selected),
                removed_lines=sum(r['aux_reduction_lines'] for r in selected),
                checked_theories=len(texts), probes=probes.name, directories=[p.name for p in runs])
    write(HERE/'validation.json',info)
    (HERE/'substitutions.diff').write_text('\n'.join(combined_diff)+'\n')
    print(info)


if __name__=='__main__':
    audit(Path(sys.argv[1]),list(map(Path,sys.argv[2:])))

