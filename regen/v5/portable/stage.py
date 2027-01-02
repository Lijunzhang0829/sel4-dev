"""Pair a stock Basic package with a separately mounted V5 method directory."""
import argparse
from pathlib import Path
import shutil

from basic.core.workspace import publish, verify
from basic.stage import stage, MODULES, PROFILES

HERE = Path(__file__).resolve().parent
SHARED = (
    "board.py assistance.py knowledge_events.py statements.py "
    "usage_examples.py proof_library.py retirement.py foundation.py live_facts.py pmtrace.py"
).split()


def prepare(key, output, data=None):
    with publish(output) as root:
        stage(key, root / "verifier", data)
        verify(root / "verifier")
        method = root / "method"
        method.mkdir()
        for name in SHARED:
            shutil.copy2(HERE.parent / "work" / name, method / name)
        for name in ("native.py", "pm"):
            shutil.copy2(HERE / name, method / name)
        shutil.copy2(root / "verifier/checker", method / "checker")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("key", choices=[*PROFILES, *MODULES, "verify"])
    cli.add_argument("output", type=Path)
    cli.add_argument("--data", type=Path)
    args = cli.parse_args()
    if args.key != "verify":
        prepare(args.key, args.output, args.data)
    verify(args.output)
    verify(args.output / "verifier")
