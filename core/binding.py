"""All executable inputs are staged flat, read-only, with no worker state."""
import hashlib
from pathlib import Path


def code_digest():
    h = hashlib.sha256()
    for path in sorted(Path(__file__).resolve().parent.iterdir()):
        if path.is_file():
            h.update(path.name.encode()+b'\0'+hashlib.sha256(path.read_bytes()).digest())
    return h.digest()
