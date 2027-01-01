from pathlib import Path
import json
import sys
from prepare import BASE, sha, marker


def verify(task):
    spec=json.loads((task/'benchmark.json').read_bytes())
    rows=spec['contracts']
    assert len(rows)==len(set(g['id'] for g in rows))==654
    assert len({g['file'] for g in rows})==12
    assert sum(g['private'] for g in rows)==268
    assert len(spec['templates'])==13
    assert {str(p.relative_to(task)) for p in task.rglob('*') if p.is_file()}=={
        'LICENSE','benchmark.json','targets.csv',*(str(BASE/f) for f in spec['templates'])}
    for f,h in spec['templates'].items():
        data=(task/BASE/f).read_bytes()
        assert sha(data)==h
        lines=data.decode().splitlines()
        selected=[g for g in rows if g['file']==f]
        assert data.count(b'by sorry /- x')==len(selected)
        for g in selected:
            assert data.count(marker(g['id']))==1
            assert ('theorem '+g['name']) in lines[g['line']-1]
    print('template checks passed')


if __name__=='__main__':
    verify(Path(sys.argv[1]))
