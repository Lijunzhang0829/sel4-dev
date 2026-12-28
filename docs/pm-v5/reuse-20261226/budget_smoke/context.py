"""Paired cold declaration replays of the four selected adapted scripts."""
import argparse
import csv
from pathlib import Path
from smoke import HERE, ASSETS, STAGE, native, digest, block, read, FORBID


def main(run, output):
    cases = read(run/'cases.json')
    checks = read(run/'confirmed.json')
    pairs = {}
    output.mkdir(parents=True)
    samples = output/'samples'
    samples.mkdir()
    for i, uid in enumerate(('pool','alpha_eq_pt','delta_eq_pg','priority')):
        winner = 'field_nq' if uid == 'priority' else 'template'
        key = uid+'__'+winner
        check = checks[key]
        data = (run/'confirm'/(key+'.input')).read_text()
        assert check['result']=='theory' and digest(data)==check['input'] and data.startswith('1')
        prefix, body = data[1:].split(chr(1))
        source = cases[uid]['source']
        decl = block(prefix,source)
        assert prefix.endswith(decl)
        common = prefix[:-len(decl)]
        assert source not in body and not FORBID.search(data)
        # One piece, no declaration or body checkpoint, same initialized Arch.
        choices = [('with_source',prefix),('without_source',common)]
        for label, pre in choices[::1 if i%2==0 else -1]:
            test = uid+'__'+label
            text = '1'+pre+body
            (samples/(test+'.input')).write_text(text)
            pairs[test] = dict(id=uid,variant=label,source=source,action=winner,
                               input_sha256=digest(text),body_sha256=digest(body))
    (samples/'index').write_text(''.join(k+'\n' for k in pairs))
    native.invoke(ASSETS,STAGE,samples,output/'context.log',validate=True)
    results={}
    for s in (output/'context.log').read_text(errors='replace').splitlines():
        if s.startswith('PM_VALIDATE '):
            _,key,code,seconds=s.split()
            results[key] = dict(**pairs[key],result=code,seconds=seconds)
            print(key,code,seconds)
    assert list(results)==list(pairs)
    assert not any(s.startswith('PROBE_PREFIX ') and s.endswith(' hit')
                   for s in (output/'context.log').read_text(errors='replace').splitlines())
    with (HERE/'context.csv').open('w') as f:
        writer = csv.DictWriter(f,fieldnames=list(next(iter(results.values()))))
        writer.writeheader()
        writer.writerows(results.values())


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run',type=Path)
    parser.add_argument('output',type=Path)
    args = parser.parse_args()
    main(args.run,args.output)

