"""Compare elaborated materialized declarations against the pinned reference sample."""
import json
from pathlib import Path
import sys


def read(file):
    rows = [json.loads(line) for line in file.read_text().splitlines() if line.startswith('{"')]
    values = {r['id']:r for r in rows}
    if len(values)!=len(rows):
        raise ValueError('duplicate id')
    return values


def compare(root):
    spec=json.loads((root/'task/benchmark.json').read_bytes())
    expected={r['id'] for r in spec['contracts']}
    reference=read(root/'reference.jsonl')
    masked=read(root/'stage.jsonl')
    if reference.keys()!=expected or masked.keys()!=expected or len(expected)!=654:
        raise ValueError('missing declarations')
    differences=[]
    unexpected={}
    for key,r in reference.items():
        if (r['type'],r['decl'])!=(masked[key]['type'],masked[key]['decl']):
            differences.append(key)
        if 'sorryAx' not in masked[key]['axioms']:
            raise ValueError('unmasked '+key)
        extra=set(r['axioms'])-{'propext','Classical.choice','Quot.sound'}
        if extra:
            unexpected[key]=sorted(extra)
    summary={'theorems':len(expected),'changed_type_or_name':differences,
             'masked_sorry':len(masked),'reference_extra_axioms':unexpected}
    (root/'elaboration.json').write_text(json.dumps(summary,indent=2)+'\n')
    if differences or unexpected:
        raise ValueError('review elaboration.json')
    print('all 654 declaration names and Lean type hashes match; no extra reference axioms')


if __name__=='__main__':
    compare(Path(sys.argv[1]))
