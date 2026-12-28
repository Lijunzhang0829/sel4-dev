"""Isolated image maker, run once as harnessagent, never by a campaign."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import subprocess
import sys
import time


def main():
    import load  # Builder-only prewarm adapter in /hot-tools.

    output = Path('/hot-output')
    cp = load.read(Path('/log/resume.json'))
    platform, = re.findall(r'^ML_IDENTIFIER=([\w.-]+)$', Path('/log/toolchain.txt').read_text(), re.M)
    os.environ.update(PM_AGENT='reconstruction', PM_RECOVERY_START=str(time.monotonic()),
                      PM_HOT_PLATFORM=platform)
    lanes = cp['recovery']['probes']
    load.check(len(lanes)+1 <= load.health.capacity(), 'Insufficient slots')

    def probe(lane):
        path = load.STATE / lane
        target = output / 'probes' / lane
        (target/platform).mkdir(parents=True)
        (target/'ROOT').write_text('session PM_Probe = Semantic_Base +\n')
        flags = [] if lane == 'probe' else ['--long'] if lane == 'probe-long' else ['--lane', lane[6:]]
        old = load.read(path / f"prefixes.json.previous.{cp['invocations']}")['keys']
        log = path/'server.log'
        load.check(not log.exists(), 'Unretired Probe log')
        proc = subprocess.Popen(load.PM+['probe-server', *flags], cwd='/work',
                                env=dict(os.environ, PM_HOT_COUNT=str(len(old))))
        try:
            def ready():
                load.check(proc.poll() is None, f'{lane} stopped during startup')
                return log.exists() and b'PROBE_READY' in log.read_bytes()
            load.await_ready(ready)
            if old:
                generation = load.restore_prefixes(lane, cp['invocations'])['generation']
            else:
                generation = load.routing.generation(path)
            load.check(generation and generation == load.routing.generation(path), 'Lost Probe')
            (path/'stop').write_text(generation)
            load.check(proc.wait(timeout=600) == 0 and (target/platform/'PM_Probe').stat().st_size,
                       f'{lane} heap save failed')
        except Exception:
            if log.exists():
                print(log.read_text(errors='replace')[-1500:], file=sys.stderr)
            raise

    with ThreadPoolExecutor(max_workers=1+len(lanes)) as pool:
        resident = pool.submit(subprocess.run, [sys.executable, '-B', '/hot-tools/hot_resident.py',
                               str(output/'resident')], check=True, cwd='/work')
        pending = [pool.submit(probe, lane) for lane in sorted(lanes)]
        resident.result()
        for future in pending:
            future.result()


if __name__ == '__main__':
    main()
