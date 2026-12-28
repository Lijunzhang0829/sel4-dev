"""Charge every reconstruction attempt, including failed attempts, before model startup."""
import datetime
import json
import math
import os
from pathlib import Path
import select
import subprocess
import time


def progress(checkpoint, elapsed):
    original = checkpoint['consumed_seconds']
    budget = checkpoint['budget_seconds']
    charged = min(budget-original,math.ceil(elapsed))
    return dict(consumed_before=original,charged_seconds=charged,
                remaining_seconds=budget-original-charged,
                reconstruction_seconds=round(elapsed,3))


def save(path,data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data,indent=2)+'\n')
    tmp.replace(path)


def verify_receipt(previous,receipt):
    if (receipt.get('targets')!=previous['verified_targets'] or
            receipt.get('pinned',-1)+receipt.get('rechecked',-1)!=receipt['targets'] or
            min(receipt['pinned'],receipt['rechecked'])<0 or
            bool(receipt['heap'])!=bool(receipt['pinned']) or
            bool(receipt['replay'])!=bool(receipt['rechecked']) or
            not receipt.get('resident') or not receipt.get('selection_hash')):
        raise ValueError('Coverage or receipt mismatch')
    index = previous.get('recovery',{})
    if receipt['heap'] and receipt['heap'] not in index.get('heaps',{}):
        raise ValueError('Unarchived recovery heap')
    obj = index.get('objects',{}).get(receipt['heap'])
    if obj and receipt.get('heap_sha256')!=obj['sha256']:
        raise ValueError('Unexpected heap digest')
    if not index.get('probes',{}).keys()<=receipt.get('probes',{}).keys():
        raise ValueError('Missing Probe receipt')


def main(log=Path('/log')):
    checkpoint = log/'resume.json'
    previous = json.loads(checkpoint.read_bytes())
    start = time.monotonic()
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    info = dict(status='rebuilding',started_at=now,selected_targets=previous['verified_targets'],
                consumed_seconds=previous['consumed_seconds'],budget_seconds=previous['budget_seconds'],
                agent_threads=previous.get('agent_threads'),native_slots=previous.get('native_slots'),
                original_started_at=previous['original_started_at'],
                run_id=previous['run_id'],invocations=previous['invocations'])
    if previous['budget_seconds']!=int(os.environ['CAMPAIGN_SECONDS']):
        raise ValueError('Budget mismatch before reconstruction')
    limit = previous['budget_seconds']-previous['consumed_seconds']
    if limit<=0:
        raise TimeoutError('No time remaining for recovery')

    def publish():
        info.update(progress(previous,time.monotonic()-start))
        info['recovery_charged_seconds'] = previous.get('recovery_charged_seconds',0)+info['charged_seconds']
        if info['status']=='reconstruction_verified' and not info['remaining_seconds']:
            raise TimeoutError('No time remaining for generation')
        for key in ('reconstruction','status'):
            save(log/(key+'.json'),info)

    def charge():
        # Only the isolated continuation copy changes. Frozen supervisors read
        # the same cumulative clock as current ones.
        segments = list(previous.get('segments',[]))
        if not segments:
            segments.append([previous['original_started_at'],0])
        segments.append([now,previous['consumed_seconds']])
        save(checkpoint,dict(previous,segments=segments,
             consumed_seconds=previous['consumed_seconds']+info['charged_seconds'],
             recovery_charged_seconds=previous.get('recovery_charged_seconds',0)+info['charged_seconds']))

    publish()
    try:
        proc = subprocess.Popen(['runuser','-u','harnessagent','--','python3','-B',str(Path(__file__).with_name('load.py'))],
                                env=dict(os.environ,PM_AGENT='reconstruction',PM_RECOVERY_START=str(start),
                                         PM_ACTIVE_ORIGIN=str(start-previous['consumed_seconds']),
                                         PM_ACTIVE_UNTIL=str(start+limit)),
                                cwd='/work',stdin=subprocess.DEVNULL,stdout=subprocess.PIPE)
        while True:
            left = limit-(time.monotonic()-start)
            if left<=0:
                raise TimeoutError('Budget exhausted during reconstruction')
            if select.select([proc.stdout],[],[],min(5,left))[0]:
                break
            publish()
        line = proc.stdout.readline()
        if not line or proc.poll() is not None:
            raise RuntimeError('Reconstruction stopped')
        receipt = json.loads(line)
        verify_receipt(previous,receipt)
        info.update(status='reconstruction_verified',receipt=receipt,
                    verified_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
        publish()
        charge()
        if Path('/work/schedule.py').is_file() and os.getenv('PM_SCHEDULER')=='adaptive':
            os.environ['PM_RECONSTRUCTION_CHILD'] = str(proc.pid)
        os.execvp('python3',['python3','-B','/task/agent_harness_campaign.py'])
    except (Exception,KeyboardInterrupt) as exc:
        info.update(status='reconstruction_failed',error=str(exc))
        publish()
        charge()
        raise


if __name__=='__main__':
    main()
