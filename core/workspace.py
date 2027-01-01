"""Publish an immutable verifier in one rename. No checker or method imports."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import tempfile


def inventory(root):
    result = {}
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            raise ValueError(f'unexpected link {path}')
        if path.is_file() and path != root/'manifest.json':
            result[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


@contextmanager
def publish(output):
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        root = Path(tmp)/'stage'
        root.mkdir()
        yield root
        (root/'manifest.json').write_text(json.dumps(inventory(root), indent=2))
        root.rename(output)


def verify(root):
    actual = inventory(root)
    if not actual or actual != json.loads((root/'manifest.json').read_bytes()):
        raise ValueError('verifier package changed')
