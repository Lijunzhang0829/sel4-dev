"""Resumable combined-module checks. No job scheduling or automatic selection."""
import hashlib
import json
from pathlib import Path

from contracts import plan


def fingerprint(spec, batch):
    h = hashlib.sha256(json.dumps([spec,batch],sort_keys=True).encode())
    for name in ('basic_cli.py','partial.py','contracts.py','coq_backend.py','query.py'):
        h.update(Path(__file__).with_name(name).read_bytes())
    return h.hexdigest()


def verify(spec, selected, batch, run, save, previous=None, size=12):
    if size < 1:
        raise ValueError('group size must be positive')
    signature = fingerprint(spec,batch)
    good = {}
    failed = {}
    if previous is not None:
        if (previous.get('kind')!='check-batch' or previous.get('signature')!=signature
                or not previous.get('pending')):
            raise ValueError('not a matching unfinished batch')
        good = previous['batch'].copy()
        if selected == previous['base'] | good:
            good.clear()
        elif selected != previous['base']:
            raise ValueError('selection changed, recheck')
        if any(batch.get(k)!=v for k,v in previous['batch'].items()):
            raise ValueError('changed candidate')
        if good:
            run(plan(spec,selected | good))
    elif batch.keys() & selected.keys():
        raise ValueError('partial replacement is unsupported')
    ordered=plan(spec,selected | batch)
    todo=[g['id'] for g,_ in ordered if g['id'] in batch and g['id'] not in selected and g['id'] not in good]
    if not todo:
        raise ValueError('no remaining candidates')
    def group(keys):
        subset={k:batch[k] for k in keys}
        try:
            # Every success checks all prior successes in the very same environment.
            run(plan(spec,selected | good | subset))
        except ValueError as exc:
            if len(keys)==1:
                failed[keys[0]]=str(exc)
            else:
                mid=len(keys)//2
                group(keys[:mid])
                group(keys[mid:])
            return
        good.update(subset)
        pending=[k for k in todo if k not in good and k not in failed]
        if pending:
            save(dict(kind='check-batch',base=selected,batch=good.copy(),
                      failures=failed.copy(),signature=signature,pending=pending))
    for start in range(0,len(todo),size):
        group(todo[start:start+size])
    if not good:
        raise ValueError(failed)
    return good,failed

