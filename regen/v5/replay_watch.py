"""Offline liveness replay. Buckets encode activity only. No actual recovery or model calls."""
from collections import Counter,defaultdict
from datetime import datetime
from pathlib import Path
import argparse
import json
import tempfile

from .tooling.vero.isabelle.watchdog import Watchdog


def replay(root):
    start = datetime.fromisoformat(json.loads((root/'log/start.json').read_bytes())['started_at']).timestamp()
    home = Path((root/'home-location').read_text().strip())
    buckets = defaultdict(list)
    for p in (home/'.codex/sessions').rglob('*.jsonl'):
        with p.open() as stream:
            for line in stream:
                obj = json.loads(line)
                t = datetime.fromisoformat(obj['timestamp']).timestamp()-start
                if t >= 0:
                    data = obj['payload']
                    buckets[int(t/5)].append((p.name,json.dumps({'payload':{
                        k:data.get(k) for k in ('type','call_id')}})))
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        (base/'sessions').mkdir()
        tick = 0
        events = Counter()
        watch = Watchdog(base,lambda k,**kw:events.update([k]),lambda:tick*5,base)
        windows = []
        last = None
        for tick in range(max(buckets)+1):
            for name,line in buckets.get(tick,()):
                with (base/'sessions'/name).open('a') as f:
                    print(line,file=f)
            candidate = watch.poll()
            if candidate and not last:
                windows.append(tick*5)
            last = candidate
        return dict(stage=root.name,warnings=events['model_silence'],
                    resumed=events['activity_resumed'],candidate_window_starts_s=windows)


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('roots',type=Path,nargs='+')
    print(json.dumps([replay(p) for p in ap.parse_args().roots],indent=2))
