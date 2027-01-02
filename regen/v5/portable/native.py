"""Read the checker's own inventory under its lock. Never issue proof receipts."""
import contextlib
import fcntl
import hashlib
import json
from pathlib import Path
import sys

import pmtrace as tr

ROOT = Path("/work")
tr.ROOT = ROOT
KEY = Path(__file__).with_name("checker").read_text().strip()


def libraries(item):
    # Basic accepts only proof/aux/imports. Never project an independent Library
    # into a selected proof or silently discard an unsupported submission.
    if "libraries" in item:
        raise ValueError("Unexpected Library in Basic selection")
    return {}


if KEY not in ("lean", "lowering", "coq"):
    sys.path.extend(["/", "/work"])
    from work.native import Inventory, atomic, digest, encode, read_file, require, theory
else:
    sys.path.append("/basic")
    import basic_cli as cli
    from contracts import dependencies

    atomic = cli.write

    def require(condition, message):
        if not condition:
            raise ValueError(message)

    def digest(data):
        return hashlib.sha256(data).hexdigest()

    def encode(obj):
        return (json.dumps(obj, sort_keys=True, ensure_ascii=False) + "\n").encode()

    def read_file(name):
        return sys.stdin.read() if name == "-" else Path(name).read_text()

    class Inventory:
        def __init__(self, synthetic=False):
            require(not synthetic, "Expected a real task")
            self.scope = KEY
            self.home = cli.STATE
            self.by_id = cli.GOALS
            self.spec = dict(cli.SPEC, benchmark_id=cli.STATE.name)

        selected = staticmethod(cli.selection)

        @contextlib.contextmanager
        def lock(self):
            with (self.home / "lock").open("a") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                yield

        def contract(self, key):
            require(key in self.by_id, f"Unknown contract {key}")
            return self.by_id[key]

        def sources(self, entries, roots):
            return {}, dependencies(self.by_id, entries, roots)
