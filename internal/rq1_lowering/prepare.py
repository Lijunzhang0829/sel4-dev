"""Pinned, source-preserving dataset for Lean 4 module-level proof synthesis."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile

REV = '3bd1195cb62b95de93641c5645f164cab5f6e74f'
BASE = Path('ProofLib/X86/Lowering')
PREFIX = 'ProofLib.X86.Lowering.'
DECL = re.compile(rb'(?m)^(?:@\[simp\] )?(?:(private|public) )?(theorem) ([^ :\n]+)')
PIN = Path(__file__).with_name('source.sha256')


def sha(b):
    return hashlib.sha256(b).hexdigest()


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2)+'\n')


def graph_order(dag):
    todo = set(dag)
    order = []
    while todo:
        ready = sorted(k for k in todo if set(dag[k]).issubset(order))
        if not ready:
            raise ValueError('cycle or unavailable import')
        order.extend(ready)
        todo.difference_update(ready)
    return order


def marker(key):
    return f'by sorry /- {key} -/'.encode()


def render(task, batch, out, partial=False):
    spec = json.loads((task/'benchmark.json').read_bytes())
    rows = spec['contracts']
    keys = {g['id'] for g in rows}
    if not isinstance(batch,dict) or not set(batch)<=keys or (not partial and set(batch)!=keys):
        raise ValueError('unexpected or missing submissions')
    if out.exists():
        raise FileExistsError(out)
    for file,digest in spec['templates'].items():
        data = (task/BASE/file).read_bytes()
        if sha(data)!=digest:
            raise ValueError('modified template: '+file)
        edits=[]
        for row in rows:
            k=row['id']
            if row['file']!=file or k not in batch:
                continue
            proof=batch[k]
            if not isinstance(proof,str) or not proof.strip():
                raise ValueError('expected proof term for '+k)
            if data.count(marker(k))!=1:
                raise ValueError('expected one marker for '+k)
            start=data.index(marker(k))-3
            replacement=proof.encode() if proof.startswith((':=','|','where')) else b':= '+proof.encode()
            edits.append((start,start+3+len(marker(k)),replacement))
        for i,j,body in reversed(edits):
            data=data[:i]+body+data[j:]
        (out/BASE).mkdir(parents=True,exist_ok=True)
        (out/BASE/file).write_bytes(data)


def prepare(root):
    if (root/'task').exists():
        raise FileExistsError('use fresh output')
    src = root/'private/src'/BASE
    pins = {f:h for h,f in (line.split() for line in PIN.read_text().splitlines())}
    if {p.name:sha(p.read_bytes()) for p in src.glob('*.lean')}!=pins:
        raise ValueError('source does not match revision')
    if (root/'private/src/lean-toolchain').read_text().strip()!='leanprover/lean4:v4.37.0':
        raise ValueError('toolchain drift')
    dag={}
    for f in sorted(src.glob('*.lean')):
        dag[f.stem]=sorted(set(re.findall(r'(?m)^(?:public )?import ProofLib\.X86\.Lowering\.(\w+)',f.read_text())))
    order=graph_order(dag)
    solutions={}
    rows=[]
    templates={}
    with tempfile.TemporaryDirectory(dir=root) as work:
        task=Path(work)/'task'
        (task/BASE).mkdir(parents=True)
        for m in order:
            file=m+'.lean'
            data=(src/file).read_bytes()
            decls=list(DECL.finditer(data))
            spans=(root/'private/spans'/(m+'.txt')).read_text().splitlines()
            spans=[tuple(map(int,l.split()[1:])) for l in spans if l.startswith('SPAN ')]
            if len(decls)!=len(spans):
                raise ValueError((m,len(decls),len(spans)))
            chunks=[]
            prev=0
            for d,(start,sep,stop) in zip(decls,spans):
                if not (prev<=d.start() and start==d.start(2) and d.end()<=sep<stop<=len(data) and data.startswith((b':=',b'|',b'where'),sep)):
                    raise ValueError((m,d.group(3),start,sep,stop))
                key='x%04d'%(len(rows)+1)
                line=(b''.join(chunks)+data[prev:d.start()]).count(b'\n')+1
                ns=PREFIX
                lead=data[:start]
                if lead.rfind(b'\nnamespace SymLocs\n')>lead.rfind(b'\nend SymLocs\n'):
                    ns+='SymLocs.'
                rows.append(dict(id=key,file=file,module=PREFIX+m,line=line,
                                 name=d[3].decode(),namespace=ns,private=d[1]==b'private',
                                 statement=data[d.start():sep].decode().rstrip()))
                chunks.extend([data[prev:sep],b':= ',marker(key)])
                solutions[key]=data[sep:stop].decode()
                prev=stop
            result=b''.join(chunks+[data[prev:]])
            if result.count(b'by sorry /- x')!=len(decls):
                raise ValueError(file)
            (task/BASE/file).write_bytes(result)
            templates[file]=sha(result)
        if (len(rows),sum(r['private'] for r in rows),len(order))!=(654,268,13):
            raise ValueError('unexpected target counts')
        spec=dict(checker='lean',revision=REV,toolchain='leanprover/lean4:v4.37.0',
                  format='in-place-term-v1',imports=dag,order=order,templates=templates,contracts=rows)
        save(task/'benchmark.json',spec)
        shutil.copy(root/'private/src/LICENSE',task/'LICENSE')
        with (task/'targets.csv').open('w') as f:
            w=csv.DictWriter(f,['id','module','line','name','private'],extrasaction='ignore')
            w.writeheader()
            w.writerows(rows)
        restored=Path(work)/'restored'
        render(task,solutions,restored)
        for file in pins:
            if (restored/BASE/file).read_bytes()!=(src/file).read_bytes():
                raise ValueError('roundtrip: '+file)
        save(root/'private/solutions.json',solutions)
        counts={}
        for m in order:
            ids=[r['id'] for r in rows if r['module']==PREFIX+m]
            counts[m]=dict(targets=len(ids),proof_lines=sum(
                sum(bool(line.strip()) for line in solutions[k].splitlines()) for k in ids))
        save(root/'report.json',dict(revision=REV,modules=counts,targets=len(rows),
             private=sum(r['private'] for r in rows),direct_imports=sum(map(len,dag.values())),
             original_sha256=pins,roundtrip=True,task_sha256=sha((task/'benchmark.json').read_bytes())))
        task.rename(root/'task')
        print('byte-roundtrip OK',len(rows),'theorems',len(templates),'files')


if __name__=='__main__':
    cli=argparse.ArgumentParser()
    cli.add_argument('root',type=Path)
    cli.add_argument('--batch',type=Path)
    cli.add_argument('--out',type=Path)
    cli.add_argument('--partial',action='store_true')
    a=cli.parse_args()
    if a.batch:
        if not a.out:
            cli.error('expected --out')
        render(a.root/'task',json.loads(a.batch.read_bytes()),a.out,a.partial)
    else:
        prepare(a.root)
