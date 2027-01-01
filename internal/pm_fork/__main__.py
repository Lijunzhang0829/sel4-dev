"""Internal v5 snapshot, branch and comparison tools. Never starts a model."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import time
import sys
import tempfile
from . import history, semantic, recorded
from .snapshot import capture, fork, lookup, summary
from .store import entries, store, read, require


def timestamp(value):
    if 'T' in value:
        point = datetime.fromisoformat(value)
        if point.tzinfo is None:
            raise argparse.ArgumentTypeError("Specify the UTC offset")
        return point
    return history._seconds(value)


def resolve(args):
    if args.snapshot:
        require(not (args.run or args.previous or args.tip), 'Select by ID or by time')
        return args.snapshot
    require(args.run, '--at requires --run')
    with store(args.vault) as db:
        return lookup(db,args.run,args.at,previous=args.previous,tip=args.tip)


def run(args):
    if args.op=='capture':
        report = capture(args.source,args.vault)
        if args.hot_cache:
            # The vault commit stands even if materializing a child heap fails.
            print('Saved snapshot', report['snapshot'], file=sys.stderr, flush=True)
            with tempfile.TemporaryDirectory(dir=args.vault.resolve().parent) as directory:
                trial = fork(args.vault,report['snapshot'],Path(directory)/'pm-cache-builder',
                             engine=args.engine,context=args.context,hot_cache=args.hot_cache)
                report['hot_pack'] = trial['hot_pack']
                report['hot_cache'] = trial['hot_cache']
        return report
    if args.op=='list':
        with store(args.vault) as db:
            rows = sorted([dict(snapshot=k,**summary(v)) for k,v in entries(db)],
                          key=lambda r:(r['run'],r['active_seconds']))
        if args.hot_cache:
            from .hot import catalog
            images = catalog(args.hot_cache)
            for row in rows:
                row['hot_packs'] = images.get(row['snapshot'], [])
        return rows
    if args.op=='check':
        def load(file):
            return json.loads((args.stage/file).read_bytes())
        cp = load('log/resume.json')
        from .planning import verify
        verify(args.stage,cp)
        with store(args.vault) as db:
            meta = read(db,cp['internal_snapshot'])['metadata']
        result = load('log/reconstruction.json')
        require(result['run_id']==meta['run'] and result['consumed_before']==meta['active_seconds'],
                'Wrong checkpoint')
        expected = meta['semantic']
        if 'internal_resident' in cp:
            require(result['receipt'].get('scope')=='internal-recorded' and
                    result['receipt'].get('selected_total')==expected['selected'], 'Wrong recorded scope')
            expected = recorded.scope(expected,load('parent-log/cutoff/selected.json'))
        if 'internal_hot' in cp:
            from .hot import verified_scope
            expected = verified_scope(args.stage.resolve(),cp,expected,result['receipt'])
        semantic.validate_rebuilt(expected,result)
        return dict(snapshot=cp['internal_snapshot'],verified=True,seconds=result['reconstruction_seconds'],
                    receipt=result['receipt'])
    if args.op=='project':
        result = history.project(args.source,args.at,include_selection=args.include_selection)
        if args.planning:
            from .planning_screen import projection
            ranking = projection(args.source, result['end_seconds'])
            require(ranking.pop('selected_ids') == result['selected_ids'], 'Projection mismatch')
            result['planning'] = ranking
        return result
    if args.op=='compare':
        return history.compare(args.left,args.right,args.start,args.end)
    key = resolve(args)
    if args.op=='fork':
        return fork(args.vault,key,args.destination,engine=args.engine or ("current" if args.planning else "frozen"),duration=args.duration,context=args.context,
                    hot=args.hot,hot_cache=args.hot_cache,planning=args.planning)
    require(not args.candidate_hot or args.hot, '--candidate-hot requires --hot for baseline')
    require(not args.destination.exists() and not args.destination.resolve().is_relative_to(args.vault.resolve()),
            'Use a fresh pair directory outside the vault')
    args.destination.mkdir(parents=True,mode=0o700)
    arms = []
    for label, engine in [('baseline','current' if args.planning else 'frozen'),('candidate','current')]:
        dest = args.destination/(args.destination.name+'-'+label)
        start = time.monotonic()
        image = args.hot if label=='baseline' else args.candidate_hot or args.hot
        report = fork(args.vault,key,dest,engine=engine,duration=args.duration,context=args.context,
                      hot=image,hot_cache=args.hot_cache,planning=args.planning and label=='candidate', controlled=args.planning)
        report['stage_seconds'] = round(time.monotonic()-start,3)
        arms.append(report)
    pair = dict(snapshot=key,branches=arms)
    if args.planning:
        from .planning import compare
        pair['planning_changes'] = compare(*(json.loads(
            (args.destination / arm['branch'] / 'log/resume.json').read_bytes()) for arm in arms))
    (args.destination/'pair.json').write_text(json.dumps(pair,indent=2)+'\n')
    return pair


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='op',required=True)
    for name in ('capture','list','fork','pair','check'):
        c = sub.add_parser(name)
        c.add_argument('vault',type=Path)
        if name in ('capture','list'):
            c.add_argument('--hot-cache',type=Path,help='Prepare or inspect separate Isabelle disk images')
        if name=='capture':
            c.add_argument('source',type=Path)
            c.add_argument('--engine',choices=['frozen','current'],default='frozen')
            c.add_argument('--context',choices=['full','recorded'],default='recorded')
        elif name=='check':
            c.add_argument('stage',type=Path)
        elif name in ('fork','pair'):
            c.add_argument('destination',type=Path)
            c.add_argument('--planning',action='store_true',
                           help='Current ProofMason with extra planning advice, candidate only in same-engine pairs')
            which = c.add_mutually_exclusive_group(required=True)
            which.add_argument('--snapshot')
            which.add_argument('--at',type=timestamp,help='Active seconds, HH:MM:SS or ISO timestamp with offset')
            c.add_argument('--run')
            c.add_argument('--tip',help='Limit time search to the lineage ending at this snapshot')
            c.add_argument('--previous',action='store_true',help='Permit rounding down to an earlier checkpoint')
            c.add_argument('--duration',type=history._seconds,help='Additional active time including recovery')
            c.add_argument('--context',choices=['full','recorded'],default='full')
            cache = c.add_mutually_exclusive_group()
            cache.add_argument('--hot',type=Path,help='Require this verified Resident and Probe pack')
            cache.add_argument('--hot-cache',type=Path,help='Reuse exact pack or build it offline once')
            if name=='pair':
                c.add_argument('--candidate-hot',type=Path,help='Separate pack for a different checker version')
            if name=='fork':
                c.add_argument('--engine',choices=['frozen','current'])
    c = sub.add_parser('project')
    c.add_argument('source',type=Path)
    c.add_argument('--at',required=True)
    c.add_argument('--include-selection',action='store_true')
    c.add_argument('--planning',action='store_true',help='Include offline task rankings at this active second')
    c = sub.add_parser('compare')
    c.add_argument('left',type=Path)
    c.add_argument('right',type=Path)
    c.add_argument('--start',required=True)
    c.add_argument('--end',required=True)
    args = p.parse_args()
    try:
        print(json.dumps(run(args),indent=2))
    except (ValueError,OSError,KeyError) as error:
        p.error(str(error))


if __name__ == '__main__':
    main()
