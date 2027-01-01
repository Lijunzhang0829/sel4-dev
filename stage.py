"""Build only the requested checker. The destination is never a live workspace."""
import argparse
from pathlib import Path
import shutil

if __package__:
    from .core.workspace import inventory, publish, verify
    from .datasets.isabelle import PROFILES, spec_for
    from .backends.isabelle.package import install
else:
    from core.workspace import inventory, publish, verify
    from datasets.isabelle import PROFILES, spec_for
    from backends.isabelle.package import install

HERE = Path(__file__).resolve().parent
CORE = HERE/'core'
MODULES = {
    'lean': ('lean', 'lean_backend.py', 'Worker.lean Audit.lean'),
    'lowering': ('lean', 'lean_inplace.py', 'Census.lean'),
    'coq': ('coq', 'coq_backend.py', 'query.py'),
}


def stage(key, output, data=None, fixture=False):
    if key not in (*PROFILES, *MODULES):
        raise ValueError('unsupported verifier')
    if fixture and key not in ('refine','crefine'):
        raise ValueError('fixtures are only for seL4 tests')
    with publish(output) as root:
        if key in PROFILES:
            if not data:
                raise ValueError('provide --data pointing at rq1-data')
            spec = spec_for(key, Path(data), fixture, correct_og=key=='echronos')
            install(root, spec, CORE, inventory)
        else:
            checker, backend, assets = MODULES[key]
            src = HERE/'backends'/checker
            dest = root/'basic'
            dest.mkdir()
            for name in ('pm','basic_cli.py','contracts.py','partial.py','binding.py'):
                shutil.copy2(CORE/name, dest/name)
            shutil.copy2(src/backend, dest/'backend.py')
            for name in assets.split():
                shutil.copy2(src/name, dest/name)
        (root/'checker').write_text(key+'\n')


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('key',choices=[*PROFILES,*MODULES,'verify'])
    cli.add_argument('output',type=Path)
    cli.add_argument('--data',type=Path)
    cli.add_argument('--smoke-only',action='store_true')
    args = cli.parse_args()
    if args.key != 'verify':
        stage(args.key,args.output,args.data,args.smoke_only)
    verify(args.output)
    print((args.output/'checker').read_text().strip(),args.output)
