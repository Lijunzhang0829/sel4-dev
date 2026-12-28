"""Resolve a process ceiling once. The gate still checks live memory per admission."""
import json
import os
from pathlib import Path
import re

GIB = 1 << 30


def resolve(request, group=Path('/sys/fs/cgroup'), affinity=None, physical=None):
    if request != 'auto' and not re.fullmatch('[1-9][0-9]*', request):
        raise ValueError("PM_NATIVE_SLOTS must be auto or a positive integer")
    cpus = len(os.sched_getaffinity(0)) if affinity is None else affinity
    memory = (os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES')
              if physical is None else physical)
    if (group/'cpu.max').is_file():
        quota, period = (group/'cpu.max').read_text().split()
        if quota != 'max':
            cpus = min(cpus, int(quota)/int(period))
    if (group/'memory.max').is_file():
        cap = (group/'memory.max').read_text().strip()
        if cap != 'max':
            memory = min(memory, int(cap))
    # Two Isabelle threads per process. Even the smallest prover reserves
    # 7 GiB and 2 GiB is left for the supervisor and other processes.
    ceiling = max(1, min(int(cpus // 2), (memory // GIB - 2) // 7))
    return dict(request=request, cpu_cores=cpus, memory_bytes=memory,
                native_slots=ceiling if request == 'auto' else int(request))


if __name__ == '__main__':
    request = os.getenv('PM_NATIVE_SLOTS', 'auto')
    resume = Path('/log/resume.json')
    if resume.is_file() and 'PM_NATIVE_SLOTS' not in os.environ:
        request = str(json.loads(resume.read_bytes()).get('native_slots', 4))
    policy = resolve(request)
    Path('/run/native-gate/resources.json').write_text(json.dumps(policy))
    print(policy['native_slots'])
