"""Join and sanity-check frozen outputs. No Docker or model required."""
from collections import Counter
from hashlib import sha256
from pathlib import Path
import csv
import json
import re
here=Path(__file__).resolve().parent

def table(stem):
    with (here/(stem+'.csv')).open() as f:
        return list(csv.DictReader(f))

def result(stem):
    return json.loads((here/(stem+'.json')).read_bytes())

def key(r):
    return r['target'],r['provider'],r['name']

def main():
    receipt=sha256((here/'citation-evidence.csv').read_bytes()).hexdigest()
    assert result('files')['evidence_sha256']==result('assumptions')['citation_evidence_sha256']==receipt
    evidence=table('reference-paths')
    keys={key(r) for r in evidence}
    assert len(keys)==len(evidence)==1550
    assert sum(int(r['sites']) for r in evidence)==2549
    for stem in ['timing','exposure','citation-evidence']:
        rows=table(stem)
        assert len(rows)==len(keys) and {key(r) for r in rows}==keys
    assert all(r['premises'] and not r['error'] for r in table('typed-declarations'))
    assert len(table('typed-declarations'))==2897
    edges={(x['provider'],x['name'],x['other'],x['alternative']):x for x in table('typed-pairs')}
    for (p,n,q,m),r in edges.items():
        assert (r['relation']=='mutual')==((q,m,p,n) in edges)
    pairs=table('strict-proofs')
    assert len({r['trial'] for r in pairs})==result('strict')['pairs']==12
    assert all(r['result']==result('strict')['results'][r['trial']]=='theory' for r in pairs)
    assert {key(r) for r in pairs}=={key(r) for r in evidence if int(r['alt_strict'])}
    assert len({key(r) for r in pairs})==9
    for g in ['all','high','core']:
        group=[r for r in evidence if g=='all' or int(r[g])]
        assert Counter(r['evidence'] for r in group)==result('outcomes')['groups'][g]['paths']
        assert result('exposure')[g]['probe']['refs']==result('timing')[g]['ready']
        for k in ('alt_strict','alt_newer','alt_mutual'):
            assert len([r for r in group if int(r[k])])==result('outcomes')['groups'][g][k]['refs']
    controls=table('site-replay')
    assert len(controls)==10 and all(all(x[k]=='theory' for k in ('orig','add','swap')) for x in controls)
    assert result('site-replay')['covers']=='theory' and result('site-replay')['reverse']=='error'
    extra=result('strict')['samples']
    assert len(extra)==4 and all(set(x['outcomes'].values())=={'theory'} for x in extra)
    assert sum(int(r['sites']) for r in controls+extra)==27
    assert len({(r['target'],r['name']) for r in controls}|{(r['target'],r['original']) for r in extra})==12
    assert len(table('local_drafts'))==2 and len(table('history-pairs'))==6
    assert len([x for x in table('duplicate-exposure') if x['limit']=='first_probe' and int(x['includes_proof'])])==6
    for name in re.findall(r'\]\(([^)]+)\)',(here/'README.md').read_text()):
        assert (here/name.split('#')[0]).exists(), name
    print('Verified declarations, references, source evidence, paired trials and report links.')

if __name__=='__main__':
    main()
