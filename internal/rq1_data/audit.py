"""Fail closed on modified benchmark files, unexpected goals or missing checker evidence."""
import json
import re
import zipfile
from prepare import OUT, LOG, sha, check


def read(p):
    return json.loads(p.read_bytes())


def audit():
    manifest = read(LOG/"manifest.json")
    paths = list(OUT.rglob("*"))
    check(not any(p.is_symlink() for p in paths), "symlink")
    check({str(p.relative_to(OUT)):sha(p) for p in paths if p.is_file()} == manifest, "public input mismatch")
    counts = {"refine":287,"crefine":309,"cisc":130,"echronos":212,"agent-hunt":393}
    results = {}
    evidence = {"summary.json", "hunt-checks.json", "refine-group.log", "crefine-group.log"}
    for name,total in counts.items():
        root = OUT/name
        spec = read(root/"benchmark.json")
        rows = spec["contracts"]
        ids = {r["id"] for r in rows}
        check(len(rows)==len(ids)==len({" ".join(r["statement"].split()) for r in rows})==total,name)
        check(not any(set(r)&{"proof","proof_body","dependencies","solution","answer"} for r in rows),name)
        if name in ("cisc","echronos"):
            for r in rows:
                template = (root/"tree"/r["file"]).read_text()
                check(template.count(r["statement"]+"\n\n(* RQ1 "+r["id"]+" *)")==1,r)
            markers = []
            for thy in (root/"tree").rglob("*.thy"):
                if "lib" in thy.relative_to(root/"tree").parts:
                    continue
                text = thy.read_text()
                markers.extend(re.findall(r"\(\* RQ1 (t\d+) \*\)",text))
                check(not re.search(r"(?m)^\s*(sorry|oops|skip_proof)\b",text), thy)
            check(set(markers)==ids and len(markers)==total,"hole coverage")
            check(len(spec["excluded"])==(3 if name=="echronos" else 0),name)
            if name=="echronos":
                check(sum(r["command"]=="schematic_goal" for r in rows)==4,"schematic count")
            session = "CISC-Kernel" if name=="cisc" else "sched_prop_final"
            for run in (("cisc-container","cisc-replay") if name=="cisc" else
                        ("echronos-original","echronos-replay")):
                evidence.add(run+".log")
                log=(LOG/(run+".log")).read_text()
                expected = session + ("_RQ1" if run=="echronos-replay" else "")
                check("Finished "+expected+" " in log and "FAILED" not in log and "CANCELLED" not in log,run)
            scope = "original and reference-filled source build"
        elif name=="agent-hunt":
            bg=(root/"background.mg").read_text()
            template=(root/"AlgTop.mg.in").read_text()
            check(len(re.findall(r"(?m)^Definition ",template))==230,"definition count")
            check(len(re.findall(r"(?m)^Theorem ",template))==393,"theorem count")
            check(not re.search(r"(?m)^\s*(?:Axiom|Admitted|admit|Qed|Proof)\b",template),"unexpected proof command")
            check(not re.search(r"(?m)^\s*(?:Admitted|admit)\b",bg),"background admission")
            names = {r["name"] for r in rows}
            check(len(names)==393 and not names.intersection(re.findall(r"(?m)^(?:Axiom|Theorem|Definition) (\w+)",bg)),
                  "background name collision")
            for r in rows:
                check(template.count(r["statement"]+"\n\n(** RQ1 "+r["id"]+" **)")==1,r["id"])
            hunt=read(LOG/"hunt-checks.json")
            checks=hunt["cases"]
            source=read(LOG/"summary.json")[name]
            check(hunt["checker"]==source["checker_sha256"] and
                  checks["raw"]["input_sha256"]==source["source_sha256"],"Hunt source or checker")
            check("rq1_missing_constant" in checks["invalid"]["output"],"negative control")
            check([checks[k]["status"] for k in ("raw","check","invalid","badproof")]==[0,0,1,1],
                  "Megalodon controls")
            check(rows[-1]["name"] in checks["badproof"]["output"],"last target")
            check(sum(r["bounty"] for r in rows)==45150,"bounty total")
            scope = "Megalodon statement check and two expected rejections"
        else:
            text=(LOG/(name+"-group.log")).read_text()
            check("RQ1_COMPLETE" in text and "***" not in text and
                  "targets "+str(total)+" sha256 "+sha(root/"benchmark.json") in text,name)
            scope="Isabelle statement check under frozen parent, no proof credit"
        results[name]=dict(count=total, scope=scope)
    archive=LOG.parent/"rq1-inputs.zip"
    with zipfile.ZipFile(archive,"w",compression=zipfile.ZIP_DEFLATED) as z:
        for path in sorted(manifest):
            item = zipfile.ZipInfo(path)
            item.compress_type = zipfile.ZIP_DEFLATED
            item.external_attr = 0o100644 << 16
            z.writestr(item,(OUT/path).read_bytes())
    with zipfile.ZipFile(archive) as z:
        check(z.testzip() is None and set(z.namelist())==set(manifest),"archive")
    result=dict(datasets=results,total=sum(counts.values()),manifest=sha(LOG/"manifest.json"),
                archive=sha(archive), files=len(manifest),
                evidence_sha256={file:sha(LOG/file) for file in sorted(evidence)})
    (LOG/"audit.json").write_text(json.dumps(result,indent=2)+"\n")
    print(json.dumps(result,indent=2))


if __name__=="__main__":
    audit()
