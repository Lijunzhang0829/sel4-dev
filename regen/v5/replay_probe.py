"""Shadow decisions with identical recorded lane occupancy. No proof execution."""
import argparse
from collections import Counter, OrderedDict
import json
from pathlib import Path

from .campaign_profile import records
from .work.pmtrace import fingerprint
from .work.routing import prefer_alternate


class Lane:
    def __init__(self):
        self.generation = self.busy = None
        self.keys = OrderedDict()
        self.body = self.segment = 1.
        self.until = 0
        self.ready = False

    def cost(self, keys, now):
        hit = max((i for i,k in enumerate(keys,1) if k in self.keys),default=0)
        wait = max(.1,self.until-now) if self.busy else 0
        return dict(hit=hit,wait=wait,finish=wait+(len(keys)-hit)*self.segment+self.body)

    def process(self, event, keys, now):
        if self.generation!=event.get('checker_id'):
            self.__init__()
            self.generation = event.get('checker_id')
        if event['event_type']=='probe_acquired':
            self.busy = event['probe_id']
            self.until = now+self.cost(keys,now)['finish']
            return
        self.busy = None
        if event.get('status') in ('service_lost','timeout','dispatch_failed'):
            self.ready = False
            return
        self.ready = True
        hit = event.get('resumed_segments',0)
        if hit:
            self.keys[keys[hit-1]] = True
            self.keys.move_to_end(keys[hit-1])
        # Only infer stored positions when the full remainder was cached.
        if event.get('stored_segments')==len(keys)-hit:
            for key in keys[hit:]:
                self.keys[key] = True
                self.keys.move_to_end(key)
                if len(self.keys)>128:
                    self.keys.popitem(last=False)
        prefix = event.get('prefix_seconds')
        if prefix is not None:
            if len(keys)>hit:
                self.segment = prefix/(len(keys)-hit)
            if not (event.get('long_requested') or event.get('warm_prefix')):
                self.body = max(.01,event['seconds']-prefix)


def shadow(root):
    state = root/'work/state'
    lanes = {name:Lane() for name in ('probe','probe-long')}
    pending = {}
    results = {k:Counter() for k in 'ABCD'}
    missing = 0
    for event in records(root/'log/timeline.jsonl'):
        kind = event['event_type']
        name = event.get('lane')
        if kind=='gate_released' and event.get('service') in lanes:
            lanes[event['service']] = Lane()
        if kind not in ('probe_queued','probe_acquired','probe_finished') or name not in lanes:
            continue
        token = event['probe_id']
        now = event['utc_ns']/1e9
        if kind!='probe_queued':
            if token in pending:
                lanes[name].process(event,pending[token],now)
                if kind=='probe_finished':
                    del pending[token]
            continue
        path = state/name/token/'input'
        if not path.is_file():
            missing += 1
            continue
        raw = path.read_bytes().decode()
        flag,ctx = raw[32:34]
        mode = flag.upper()
        if flag.islower() != bool(event.get("step_cache")):
            raise ValueError('Inconsistent command cache flag '+token)
        *prefix,body = raw[34:].split(chr(1))
        expected = 'L' if event.get('long_requested') else 'W' if event.get('warm_prefix') else 'S'
        if raw[:32]!=token or expected!=mode or fingerprint([ctx,prefix,body])!=event['request_hash']:
            raise ValueError('Inconsistent Probe input '+token)
        keys = [fingerprint([ctx,prefix[:i]]) for i in range(1,len(prefix)+1)]
        pending[token] = keys
        if mode!='S' or event.get('agent_id')=='reconstruction':
            continue
        primary,extra = lanes['probe'],lanes['probe-long']
        first,second = primary.cost(keys,now),extra.cost(keys,now)
        for policy,counts in results.items():
            counts['requests'] += 1
            if extra.ready and not extra.busy and prefer_alternate(policy,first,second):
                counts['borrow'] += 1
                counts['lost_prefix_segments'] += max(0,first['hit']-second['hit'])
                counts['gained_prefix_segments'] += max(0,second['hit']-first['hit'])
    return dict(mode='shadow',missing_inputs=missing,unfinished=len(pending),policies=results)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run',type=Path)
    print(json.dumps(shadow(parser.parse_args().run),indent=2))
