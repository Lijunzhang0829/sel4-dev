"""Audit both isolated RQ1 semantic parents and record their exact SHA-256 bindings."""
import json
import re
from pathlib import Path
from prepare import ROOT, OUT, LOG, check, save, sha

result = {}
for name, count in [('cisc',130), ('echronos',212)]:
    d = ROOT/'semantic'/name
    heap, = (d/'heaps').glob('*/Semantic_Base')
    rows = json.loads((d/'contracts.json').read_bytes())['contracts']
    source = json.loads((OUT/name/'benchmark.json').read_bytes())['contracts']
    check(len(rows)==len(source)==count,name)
    changes = []
    for r,orig in zip(rows,source):
        check(all(r[k]==orig[k] for k in ('id','file','line','command')), r['id'])
        if r['statement']!=orig['statement']:
            changes.append(r['id'])
            check(re.sub(r'\(\*.*?\*\)',' ',orig['statement'],flags=re.S)==r['statement'],r['id'])
        test=d/'test'/('Check_'+Path(r['file']).name)
        check(test.read_text().count(r['statement']+'\noops')==1,r['id'])
    thys = list((d/'base').rglob('*.thy'))
    for p in thys:
        text=p.read_text()
        check(not re.search(r'(?m)^\s*(sorry|oops|skip_proof|oracle)\b',text),p)
        if 'lib' not in p.parts:
            check(not re.search(r'(?m)^\s*(lemma|theorem|schematic_goal)\b',text),p)
    check(sum(p.read_text().count('\noops\n') for p in (d/'test').glob('*.thy'))==count,name)
    logs=[LOG/f'sem-{name}.log',LOG/f'sem-{name}-test.log',LOG/f'smoke-{name}.log']
    for path,tag in zip(logs,['Finished Semantic_Base ', 'Finished Check ', 'PASS resident']):
        check(tag in path.read_text() and 'FAILED' not in path.read_text(),path)
    smoke=logs[-1].read_text()
    check('PASS probe' in smoke and 'Undefined locale' in smoke and 'Arch' in smoke,name)
    check(smoke.count('PROBE_FINISHED')==smoke.count('HARNESS_COMPLETE')==2,name)
    check(smoke.count('PROBE_ERROR')==smoke.count('*** Candidate check failed')==1,name)
    result[name]=dict(targets=count,comment_only=changes,
        staged={r['id']:r['requires'] for r in rows if 'requires' in r},
        locale_count=sum(bool(r['context']) for r in rows),
        heap=str(heap),heap_sha256=sha(heap),contracts_sha256=sha(d/'contracts.json'),
        source_sha256={str(p.relative_to(d)):sha(p) for p in sorted(d.rglob('*'))
                       if p.is_file() and p.relative_to(d).parts[0] in ('base','test')},
        logs={p.name:sha(p) for p in logs})
    print(name,count,changes,sha(heap))
check(result['cisc']['heap_sha256']!=result['echronos']['heap_sha256'],'heap collision')
save(LOG/'semantic-audit.json',result)
