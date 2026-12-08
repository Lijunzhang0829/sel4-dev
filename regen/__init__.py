"""Proof generation harness."""

# Machine B runs the host supervisor on Python 3.8, while the harness uses the
# Python 3.9 pathlib containment API.  Keep every existing call site and its
# fail-closed path semantics identical on the older host runtime.
from pathlib import Path
import hashlib


if not hasattr(Path, 'is_relative_to'):
    def _is_relative_to(self, other):
        try:
            self.relative_to(other)
        except ValueError:
            return False
        return True

    Path.is_relative_to = _is_relative_to


if not hasattr(hashlib, 'file_digest'):
    def _file_digest(stream, digest):
        value=hashlib.new(digest) if isinstance(digest,str) else digest()
        for chunk in iter(lambda:stream.read(1024*1024),b''):
            value.update(chunk)
        return value

    hashlib.file_digest = _file_digest


def removeprefix(value, prefix):
    return value[len(prefix):] if value.startswith(prefix) else value


def removesuffix(value, suffix):
    return value[:-len(suffix)] if suffix and value.endswith(suffix) else value
