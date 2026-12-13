"""Extract only sources included in a completed clean build."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from regen.checker._runtime_io import digest
from regen.planning.schema import NAME_RE


def export_repository(run, destination):
    destination = Path(destination)
    seal = json.loads((Path(run) / 'repository-seal.json').read_text())
    checksum = seal.pop('repository_seal')
    build = seal['build']
    sources = build['source_files']
    order = build['theories']
    if (digest(seal) != checksum or build['verdict'] != 'green'
            or build['session'] != 'Generated_Refine' or not order
            or len(set(order)) != len(order) or set(order) != set(sources)
            or len(order) != len(seal['theories'])
            or not all(NAME_RE.fullmatch(name) for name in order)
            or hashlib.sha256(build['root_content'].encode()).hexdigest() != build['root_sha256']):
        raise ValueError('Invalid repository seal or source manifest')
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as staging:
        root = Path(staging) / 'repository'
        root.mkdir()
        (root / 'ROOT').write_bytes(build['root_content'].encode())
        for name in order:
            (root / (name + '.thy')).write_bytes(sources[name].encode())
        root.rename(destination)
    return dict(repository_seal=checksum, theories=order, directory=str(destination))
