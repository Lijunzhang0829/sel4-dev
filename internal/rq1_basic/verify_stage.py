"""Check the staged tools and immutable task files before launching a container."""
from pathlib import Path
import hashlib
import json
import sys


def verify(stage, name, smoke=False):
    manifest = json.loads((stage/'manifest.json').read_bytes())
    profile = json.loads((stage/'task/profile.json').read_bytes())
    if profile['name'] != name or (profile.get('smoke_only') and not smoke):
        raise ValueError('wrong dataset or isolated test fixture')
    files = {}
    for sub in ('task','work','tooling'):
        for f in (stage/sub).rglob('*'):
            rel = f.relative_to(stage)
            if f.is_symlink():
                raise ValueError(f'unexpected link {rel}')
            if f.is_file():
                files[str(rel)] = hashlib.sha256(f.read_bytes()).hexdigest()
    if files != manifest:
        raise ValueError('stage does not match manifest')


if __name__ == '__main__':
    verify(Path(sys.argv[1]),sys.argv[2],sys.argv[3]=='smoke')
