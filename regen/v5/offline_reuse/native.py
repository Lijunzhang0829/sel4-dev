"""Offline Isabelle runner. No launch of a campaign, no access to the campaign home."""
from pathlib import Path
import argparse
import hashlib
import json
import subprocess
import tempfile
import time


IMAGE = "sha256:8e7ee430544e004b57343636038d5ce155c128e5ee002a22821cbeaa6f66d324"
HERE = Path(__file__).resolve().parent
SHELL = r"""set -eu
mkdir -p /work/home/.isabelle/etc /work/tmp
cd /work
export HOME=/work/home USER_HOME=/work/home TMPDIR=/work/tmp L4V_ARCH=ARM
cp /code/settings /work/home/.isabelle/etc/settings
echo 'ML_OPTIONS="--minheap 3600"' >> /work/home/.isabelle/etc/settings
echo 'ISABELLE_TMP_PREFIX="$TMPDIR/isabelle"' >> /work/home/.isabelle/etc/settings
/workspace/verification/isabelle/bin/isabelle process -d /sel4-project/verification/l4v -d /semantic-base -l Semantic_Base -o threads=2 -o quick_and_dirty=false -o parallel_proofs=0 -e "$(cat /code/check.ML)"
printf 'PM_MEMORY '; cat /sys/fs/cgroup/memory.peak
"""


def invoke(assets, run, samples, out, fast=False, simplify=False, validate=False, retry=False):
    original = (run / 'work/probe.ML').read_bytes()
    if hashlib.sha256(original).hexdigest() != '640023378e39dd05d1b50eff2772eec04464d3cd6698a2ad532c5e3adf43c7bc':
        raise ValueError("Probe evaluator changed")
    launch = (run / 'task/launch.sh').read_text()
    settings = launch[launch.index('ML_OPTIONS='):launch.index('\nSETTINGS\n')]
    with tempfile.TemporaryDirectory() as tmp:
        code = Path(tmp)
        if retry:
            (code/'retry').touch()
        if simplify:
            (code/'simplify').touch()
        if fast:
            (code/'fast').touch()
        (code/'settings').write_text(settings+'\n')
        (code/'check.ML').write_text(original.decode().split('  val req = Path.explode "request"')[0] +
                                     (HERE/('validate.ML' if validate else 'assess.ML')).read_text())
        args = ['docker','run','--rm','--pull=never','--network','none','--cpus','3',
                '--memory','11g','--memory-swap','11g','--pids-limit','512']
        for source, name in [(code,'/code'),(samples,'/samples'),
                             (assets/'isabelle','/workspace/verification/isabelle'),
                             (assets/'l4v','/sel4-project/verification/l4v'),
                             (assets/'semantic-base','/semantic-base'),(assets/'heaps','/parent-heaps')]:
            args += ['-v',str(source.resolve(strict=True))+':'+name+':ro']
        start = time.monotonic()
        with out.open('wb') as log:
            subprocess.run(args+[IMAGE,'bash','-c', SHELL], stdout=log, stderr=subprocess.STDOUT, check=True)
        if b"PM_END" not in out.read_bytes():
            raise ValueError("Missing completion record")
        print(out.name, round(time.monotonic()-start,2),flush=True)


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    for key in ('assets','run','samples','out'):
        cli.add_argument(key,type=Path)
    cli.add_argument('--fast',action='store_true')
    cli.add_argument('--simplify',action='store_true')
    cli.add_argument('--validate',action='store_true')
    cli.add_argument('--retry',action='store_true')
    args=cli.parse_args()
    invoke(args.assets,args.run,args.samples,args.out,args.fast,args.simplify,args.validate,args.retry)
