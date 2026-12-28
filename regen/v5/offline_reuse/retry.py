"""Separate longer replay of exposure cases censored during prefix reconstruction."""
from pathlib import Path
import argparse
import shutil
from score import parse


def select(work):
    dest = work / "retry"
    dest.mkdir()
    paths=[work/("exposed-"+x+".log") for x in ("methods","commands")]
    incomplete={i for p in paths for i,r in parse([p])[0].items() if r["status"].startswith("miss_")}
    for i in sorted(incomplete):
        for suffix in (".input",".names"):
            shutil.copyfile(work/"exposed"/(i+suffix),dest/(i+suffix))
    (dest/"index").write_text("\n".join(sorted(incomplete)))
    print(len(incomplete),"prefix retries",flush=True)


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("work",type=Path)
    select(ap.parse_args().work)
