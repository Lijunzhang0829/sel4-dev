"""Read-only container preflight of staged logs and sessions. No Codex process or API."""
import argparse
import json
from pathlib import Path
import subprocess


def inspect_stage():
    from vero.isabelle import campaign_log as audit
    from vero.isabelle.telemetry import EventLog, normalize_usage
    import sys
    sys.path.insert(0,'/work')
    from native import Inventory
    basic = Path('/task/verification-only').is_file()
    root = Path('/log')
    cp = json.loads((root/'resume.json').read_bytes())
    run = cp['run_id']
    n = cp['invocations']
    log = EventLog.open(root/'metrics')
    assert log.run_id == run and log.get(f'end:{run}:{n:04d}')
    assert not log.get(f'start:{run}:{n+1:04d}') and not (root/'start.json').exists()
    assert not (root/f'events-{n+1:04d}.jsonl').exists()
    assert next(x['thread_id'] for x in audit.lines(root/'events-0001.jsonl')
                if x.get('type')=='thread.started') == cp['thread_id']
    assert audit.sha(Path('/task/benchmark.json'))==cp['benchmark_sha256']
    assert basic == (cp['board_sha256'] is None)
    for name in (('selected',) if basic else ('selected', 'board')):
        assert audit.sha(Path('/work/state/refine')/(name+'.json')) == cp[name+'_sha256']
    for rel,sha in cp['tools'].items():
        assert audit.sha((Path('/internal') if rel.startswith('tooling/') else Path('/'))/rel)==sha,rel
    records = log.events()
    projection = list(audit.lines(root/'metrics/events.jsonl'))
    assert len(records)==len(projection) and {x['event_id']:x for x in records}=={x['event_id']:x for x in projection}
    responses = [x for x in records if x['kind']=='response_usage']
    raw = {}
    threads = []
    for p in Path('/agent-home/.codex/sessions').rglob('*.jsonl'):
        threads.append(p.stem[-36:])
        for x in audit.lines(p):
            assert not x.get('torn')
            if x['type']=='token_usage_record':
                a = x['payload']
                raw[a['response_id']] = normalize_usage(a['usage'])
    assert cp['thread_id'] in threads and len(responses)==len(raw)
    assert {x['response_id']:x['usage'] for x in responses}==raw
    # Board read methods only. Inventory.__init__ opens a transaction lock for writing.
    inv = Inventory.__new__(Inventory)
    inv.scope = "refine"
    inv.home = Path('/work/state/refine')
    inv.index = inv.home/'selected.json'
    inv.spec = json.loads(Path('/task/benchmark.json').read_bytes())
    inv.by_id = {x['id']:x for x in inv.spec['contracts']}
    assert len(inv.selected())==cp['verified_targets']
    if basic:
        tasks = inv.by_id.keys() - inv.selected().keys()
        jobs = []
    else:
        from board import Board
        board = Board(inv)
        tasks = board.tasks()
        jobs = board.poll([],0)
    assert len(tasks)+len(inv.selected())==len(inv.by_id)
    print(json.dumps(dict(verified=len(inv.selected()),open_targets=len(tasks),jobs=len(jobs),
        pending=sum(j['state'] in ('queued','running') for j in jobs),threads=len(threads),
        responses=len(raw),metrics=len(records),tool_files=len(cp['tools']),
        remaining_seconds=cp['budget_seconds']-cp['consumed_seconds'])))


def preflight(stage):
    cp = json.loads((stage/'log/resume.json').read_bytes())
    old = json.loads(subprocess.check_output(['docker','inspect',cp['previous_container']]))[0]
    args = ['docker','run','--rm','--network','none','--read-only','--memory','1g','--cpus','1',
            '-e','PYTHONPATH=/internal/tooling','-v',str(Path(__file__).resolve())+':/check.py:ro']
    for src,dest in [('work','work'),('task','task'),('log','log'),('agent-home','agent-home'),('tooling','internal/tooling')]:
        args.extend(['-v',f'{stage/src}:/{dest}:ro'])
    subprocess.run(args+[old['Image'],'python3','-B','/check.py','--inside'],check=True)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage',nargs='?',type=Path)
    parser.add_argument('--inside',action='store_true')
    args = parser.parse_args()
    if args.inside:
        inspect_stage()
    else:
        preflight(args.stage.resolve())
