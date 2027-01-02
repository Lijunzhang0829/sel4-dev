"""Experimental offline batch replay, separate from the frozen generation CLI."""
import argparse
import json
from pathlib import Path
import tempfile
import subprocess

HERE = Path(__file__).resolve().parent
if __package__:
    from .contracts import plan
    from .lean_inplace import normalize
    from .isabelle import isabelle
else:
    from contracts import plan
    from lean_inplace import normalize
    from isabelle import isabelle


def lean(ordered, imports=None, spec=None, full=True):
    with tempfile.TemporaryDirectory() as d:
        task=Path(d)/'task.json'
        task.write_text(json.dumps(spec or dict(imports=imports or ['Init'], contracts=[g for g,_ in ordered])))
        batch=json.dumps({g['id']:item for g,item in ordered})
        inplace=spec is not None and spec.get('format')=='in-place-term-v1'
        if inplace:
            fixed=HERE.parents[1]/'reports/pm-internal/x86-lowering/task/benchmark.json'
            if json.loads(fixed.read_bytes())!=spec:
                raise ValueError('unsupported in-place dataset')
        cmd=['bash',HERE/'lowering.sh'] if inplace else ['bash',HERE/'lean.sh',task]
        budget="--timeout 1800" if inplace else ""
        script="""cat >files/batch <<'END'
%s
END
./pm check-batch files/batch %s >files/receipt
./pm accept "$(cut -d' ' -f1 files/receipt)"
./pm build %s %s
""" % (batch, budget, budget, "--full" if full else "")
        return subprocess.run(cmd,input=script,text=True).returncode


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checker',choices=['lean','isabelle'])
    parser.add_argument('source',type=Path,help='Lean fixture JSON or Isabelle stage')
    parser.add_argument('batch',type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--full', action='store_true', default=True, help='require every contract (default)')
    mode.add_argument('--partial', dest='full', action='store_false', help='diagnostic only')
    args=parser.parse_args()
    src=args.source if args.checker=='lean' else args.source/'task/benchmark.json'
    spec=json.loads(src.read_bytes())
    batch=json.loads(args.batch.read_bytes())
    if args.checker=='lean' and spec.get('format')=='in-place-term-v1':
        batch=normalize(batch)
    order=plan(spec,batch)
    if args.full and len(order)!=len(spec['contracts']):
        parser.error('incomplete submission')
    if args.checker=='lean':
        raise SystemExit(lean(order,spec=spec,full=args.full))
    raise SystemExit(isabelle(args.source,order,full=args.full))
