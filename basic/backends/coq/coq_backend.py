"""In-place Coq backend. Compile only complete proposals, never use placeholders."""
import hashlib
from query import Prefix
from pathlib import Path
import re
import subprocess
import tempfile

MODULE_BATCH = True
TASK = Path("/task/templates")
BASE = Path("/base")
ROOT = "SeKVMProof.Proof"
FLAGS = ["-R", "/base/LayerSem", "LayerSem", "-R", "/base/SeKVMProof/Proof", ROOT]
DENY = re.compile(r"\b(?:admit|give_up|Admitted|Abort|Axiom[s]?|Conjecture|Parameter[s]?|"
                  r"Declare|Load|Import|Export|Require|Module|Section|End|Redirect|Cd|Add|Remove|"
                  r"Set|Unset|Extraction|Extract|Include|Derive|Definition|Theorem|Lemma|Proof|"
                  r"Defined|Save|Qed|Ltac2?|Goal|Obligation[s]?|native_compute|"
                  r"\w*_no_check|exact_no_check|abstract_no_check)\b")


def normalize(batch):
    return {k:dict(proof=v, imports=[], aux='') if isinstance(v,str) else v
            for k,v in batch.items()}


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def validate_base(spec):
    if not spec["base"] or set(spec["base"]) != {
            str(p.relative_to(BASE)) for p in BASE.rglob("*") if p.is_file()}:
        raise ValueError("unexpected semantic base files")
    for path, digest in spec["base"].items():
        if sha(BASE/path) != digest:
            raise ValueError("changed dependency "+path)
    if subprocess.check_output(["coqc","-print-version"],text=True).split()[0]!=spec["toolchain"]:
        raise ValueError("wrong Coq version")


def safe(text):
    if DENY.search(text) or any(x in text for x in ("(*","*)",'"',"\x00","#[","...")):
        raise ValueError("unsupported vernacular, comment, string or unsafe tactic")


def tactics(text):
    safe(text)
    # Keep every sentence inside the harness-owned Proof ... Qed block.
    for s in re.split(r"\.(?=\s|$)",text):
        start = re.sub(r"^[\s{}+*-]*","",s)
        if start and not re.match(r"(?:[a-z_(]|[0-9]+:|all:)",start):
            raise ValueError("expected tactic sentences only")
    return text


def auxiliary(text):
    if not text.strip():
        return ""
    m=re.fullmatch(r"\s*Lemma\s+(pm_\w+)\s*:\s*(.+?)\.\s*Proof\.(.+)\bQed\.\s*",text,re.S)
    if not m or re.search(r"\.(?=\s|$)",m[2]):
        raise ValueError("expected one Lemma pm_name : type. Proof. tactics. Qed.")
    safe(m[2])
    return f"Lemma {m[1]} : {m[2]}.\nProof.\n{tactics(m[3])}\nQed.\n"


def sources(spec, ordered, target=None):
    goals={g["id"]:g for g in spec["contracts"]}
    edits={}
    for row,item in ordered:
        k=row["id"]
        g=goals[k]
        for dep in item["imports"]:
            if goals[dep]["file"]!=g["file"] or goals[dep]["line"]>=g["line"]:
                raise ValueError("only earlier same-module providers are visible")
        edits[k]=auxiliary(item["aux"])+g["statement"]+"\nProof.\n"+tactics(item["proof"])+"\nQed.\n"
    if target:
        edits[target]=edits.get(target,"")
    result={}
    for file in sorted({goals[k]["file"] for k in edits}):
        template=TASK/file
        if sha(template)!=spec["templates"][file]:
            raise ValueError("changed template "+file)
        result[file]=re.sub(r"\(\* PM:(s\d+) \*\)",lambda m:edits.get(m[1],""),template.read_text())
    return result


def checked(args, cwd):
    # No shell. Kill the active process on a CLI/service alarm.
    p=subprocess.Popen(args,cwd=cwd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
    try:
        out=p.communicate()[0]
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
    if p.returncode:
        raise ValueError(out[-5000:] or f"checker exit {p.returncode}")
    return out


def compile_one(file, source, audit):
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/file
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(source)
        flags=FLAGS+["-Q",d,ROOT]
        out=checked(["coqc","-q",*flags,file],d)
        if not path.with_suffix(".vo").is_file():
            raise ValueError("missing kernel object")
        if audit:
            module=ROOT+"."+file[:-2].replace("/",".")
            checked(["coqchk","-silent",*flags,"-norec",module],d)
        return out


class Worker:
    def __init__(self,spec):
        self.spec=spec
        validate_base(spec)
        self.cache={}
        self.prefix=Prefix(FLAGS)

    def run(self,ordered,target=None,query="",cache=True,diagnostic=False):
        if diagnostic:
            if not target:
                raise ValueError("supply a query target")
            commands=[s.strip() for s in re.split(r"\.(?=\s|$)",query) if s.strip()]
            if len(commands)>8 or any(not re.fullmatch(
                    r"(?:Check|Print|About|Search) [a-zA-Z_]\w*'*(?:\.[a-zA-Z_]\w*'*)*",cmd)
                    for cmd in commands):
                raise ValueError("expected up to eight single-identifier queries")
            goal=next(g for g in self.spec["contracts"] if g["id"]==target)
            file=goal["file"]
            earlier=[(g,i) for g,i in ordered if g["file"]==file and g["line"]<goal["line"]]
            path=TASK/file
            if sha(path)!=self.spec["templates"][file]:
                raise ValueError("changed template "+file)
            prefix=path.read_text().split("(* PM:"+target+" *)")[0]
            for g,i in earlier:
                prefix=prefix.replace("(* PM:"+g["id"]+" *)",auxiliary(i["aux"])+
                    g["statement"]+"\nProof.\n"+tactics(i["proof"])+"\nQed.\n")
            return self.prefix.run((file,hashlib.sha256(prefix.encode()).digest()),prefix,commands,cache)
        files=sources(self.spec,ordered,target)
        reuse=0
        output=[]
        for file,source in files.items():
            key=hashlib.sha256(source.encode()).digest()
            if cache and self.cache.get(file,(None,))[0]==key:
                reuse+=1
                out=self.cache[file][1]
            else:
                out=compile_one(file,source,False)
                if cache:
                    self.cache[file]=(key,out[-5000:])
            if out.strip():
                output.append(out[-5000:])
        return dict(ok=True,checked=len(ordered),reuse=reuse,modules=len(files),
                    output="\n".join(output)[-5000:])

    def close(self):
        self.prefix.close()
        self.cache.clear()


def compile_modules(spec,ordered):
    validate_base(spec)
    if not ordered:
        raise ValueError("empty selection")
    for file,src in sources(spec,ordered).items():
        compile_one(file,src,True)


FORMAT = 'coq-sekvm-v1'


def header(name):
    return "(* "+name+" *)"


def probe_options(target, diagnostic):
    if not target:
        raise ValueError("Coq query requires target")
    return dict(target=target, diagnostic=diagnostic)
