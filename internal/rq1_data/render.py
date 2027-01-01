"""Fill an in-place RQ1 template for offline checking. No proof search."""
import json
from pathlib import Path
import re
import shutil
import argparse


def render(src, proposals, output):
    goals = json.loads((src / "benchmark.json").read_bytes())["contracts"]
    items = json.loads(proposals.read_bytes())
    ids = {g["id"] for g in goals}
    if set(items) != ids or len(ids) != len(goals):
        raise ValueError("expected exactly one entry per target")
    if not all(isinstance(v,str) and v.strip() for v in items.values()):
        raise ValueError("empty proof")
    if output.exists():
        raise FileExistsError(output)
    seen = set()

    def replace(m):
        gid = m[1]
        if gid in seen:
            raise ValueError(gid)
        seen.add(gid)
        return items[gid]

    if (src / "tree").exists():
        shutil.copytree(src/"tree", output)
        for path in output.rglob("*.thy"):
            path.write_text(re.sub(r"\(\* RQ1 (t\d+) \*\)",replace,path.read_text()))
    else:
        text = (src/"background.mg").read_text() + (src/"AlgTop.mg.in").read_text()
        output.write_text(re.sub(r"\(\*\* RQ1 (m\d+) \*\*\)",replace,text))
    if seen != ids:
        raise ValueError("incorrect template coverage")
    print(src.name, "rendered",len(seen))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("src","proposals","output"):
        p.add_argument(key, type=Path)
    render(**vars(p.parse_args()))
