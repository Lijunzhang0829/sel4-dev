"""Check the exact 393-goal template with Megalodon and a failing final declaration."""
import json
from pathlib import Path
import subprocess
from prepare import IN, OUT, LOG, check, sha
from render import render
from tempfile import TemporaryDirectory

src = OUT / "agent-hunt"
goals = json.loads((src/"benchmark.json").read_bytes())["contracts"]
checker = IN/"megalodon"
check(sha(checker) == "0600778828a3fd071cb59fdd5c7763a6813ee6128b4817fcafb4a8cfe8893210","checker")
image = subprocess.check_output(["docker","image","inspect","ubuntu:20.04","--format","{{.Id}}"],text=True).strip()
cmd = ["docker","run","--rm","--network","none","--user","65534:65534","--memory","2g",
       "--cpus","2","--cap-drop=ALL","--security-opt","no-new-privileges","--read-only",
       "-v",f"{checker.resolve()}:/mg:ro","-v","/usr/lib/x86_64-linux-gnu:/deps:ro"]
data = {}
with TemporaryDirectory() as tmp:
    work = Path(tmp)
    proposal = work/"admissions.json"
    proposal.write_text(json.dumps({g["id"]:"admit.\nAdmitted." for g in goals}))
    render(src,proposal,work/"test.mg")
    check(sha(work/"test.mg")==sha(IN/"check.mg"),"template drift")
    text = (work/"test.mg").read_text()
    check(text.count("\nAdmitted.") == 393, "incorrect placeholder count")
    (work/"badproof.mg").write_text(text.replace(goals[-1]["statement"]+"\n\nadmit.\nAdmitted.",
                                                 goals[-1]["statement"]+"\nQed."))
    check((work/"badproof.mg").read_text().count("\nAdmitted.") == 392, "control not applied")
    for case,path in [("raw",IN/"initial.mg"),("check",work/"test.mg"),("invalid",IN/"invalid.mg"),
                      ("badproof",work/"badproof.mg")]:
        r = subprocess.run(cmd+["-v",f"{path.resolve()}:/input.mg:ro",image,
                           "/deps/ld-linux-x86-64.so.2","--library-path","/deps","/mg","/input.mg"],
                           capture_output=True,text=True,timeout=180)
        msg = r.stdout + r.stderr
        (LOG/f"hunt-{case}.log").write_text(msg)
        print(case,r.returncode,msg[-180:],flush=True)
        data[case] = dict(status=r.returncode, input_sha256=sha(path), output=msg[-500:])
        check(r.returncode == (0 if case in ("raw","check") else 1), case)
        if case == "invalid":
            check("rq1_missing_constant" in msg, "did not reach last theorem")
        if case == "badproof":
            check("Failure" in msg, "wrong error type")
(LOG/"hunt-checks.json").write_text(json.dumps(dict(cases=data, checker=sha(checker),
      image=image, scope="statement elaboration only, zero proofs credited"),indent=2)+"\n")
