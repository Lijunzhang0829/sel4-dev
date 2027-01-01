"""Trusted preparation only. The generator never sees the original tree."""
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path("reference/SeKVMProof/Proof")
TARGETS = sorted(ROOT.glob("*/*/*Proof.v"))
PAT = re.compile(r"(?ms)^ *(Lemma +(\w+)\b.*?)[ \t]*\n *Proof\.(.*?)\bQed\.")
assert len(TARGETS) == 422
assert len(list(ROOT.rglob("*.v"))) == 738

def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()

def stage(dest, complete):
    task = dest / "task"
    task.mkdir(parents=True)
    goals, templates, base = [], {}, {}
    for p in TARGETS:
        rel = str(p.relative_to(ROOT))
        src = p.read_text()
        assert p.name in ("RefProof.v","CodeProof.v")
        assert not re.search(r'\b(?:Admitted|Abort|Defined)\.',src)
        parts = []
        pos = 0
        count = 0
        restored = []
        for m in PAT.finditer(src):
            statement, name, proof = m.groups()
            assert statement.endswith(".") and statement.count("Lemma ") == 1
            k = "s%04d" % (len(goals)+1)
            parts.append(src[pos:m.start()])
            restored.extend([parts[-1],m.group()])
            parts.append("(* PM:"+k+" *)")
            goals.append(dict(id=k, file=rel, name=name, statement=statement,
                              line=1+src.count("\n",0,m.start())))
            pos = m.end()
            count += 1
        parts.append(src[pos:])
        assert "".join(restored)+parts[-1] == src
        assert count == len(re.findall(r"(?m)^ *Lemma ",src)) == src.count("Qed."), rel
        skeleton = "".join(parts)
        assert not re.search(r"\b(?:Lemma |Proof\.|Qed\.)",skeleton), rel
        out = task/"templates"/rel
        out.parent.mkdir(exist_ok=True, parents=True)
        out.write_text(skeleton)
        templates[rel] = digest(out)
    assert len(goals) == 851
    if complete:
        for tree in (ROOT, Path("reference/LayerSem")):
            entries = (tree/"_CoqProject").read_text().splitlines()
            for p in sorted(tree/e.strip() for e in entries if e.strip().endswith(".v")):
                if p in TARGETS:
                    continue
                for f in (p,p.with_suffix(".vo")):
                    rel = str(f.relative_to("reference"))
                    out = dest/"base"/rel
                    out.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copyfile(f,out)
                    base[rel] = digest(out)
        assert len(base)==2*(316+20)
    spec = dict(format="coq-sekvm-v1",contracts=goals,templates=templates,
                toolchain="8.16.1",base=base,
                upstream="columbia/osdi23-paper114-ae@7547d8c7e573cdc2d4b5be851dc3ebe342b8ce55",
                archive=digest(Path("ae.tgz")))
    assert spec["archive"]=="7868d0ff2b6e6526a737b957b6973e938226654d92a8d32e6159b443d5b2bc3b"
    (task/"benchmark.json").write_text(json.dumps(spec,sort_keys=True))
    print(len(goals),len(templates),len(base),digest(task/"benchmark.json"))

if __name__ == "__main__":
    stage(Path(sys.argv[1]), "--complete" in sys.argv)
