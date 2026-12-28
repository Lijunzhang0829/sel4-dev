"""Audit an archived experiment, without sending requests to a model or checker."""
import argparse
import json
from pathlib import Path

from .archive import load
from .model import Report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--groups", type=Path, help="Historical groups bound to this benchmark")
    parser.add_argument("--output", type=Path, help="New private directory for per-target evidence")
    args = parser.parse_args()
    report = Report(**load(args.root, args.groups)).run()
    summary = json.dumps(report.pop("summary"), sort_keys=True, indent=2)
    if args.output:
        args.output.mkdir(mode=0o700)
        (args.output/"summary.json").write_text(summary+"\n")
        for key, records in report.items():
            with (args.output/(key+".jsonl")).open("x") as f:
                for r in records:
                    print(json.dumps(r, sort_keys=True), file=f)
    print(summary)


if __name__ == "__main__":
    main()
