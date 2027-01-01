"""One diagnostic-only Coq toplevel per Probe lane. Never issues a receipt."""
from pathlib import Path
import os
import re
import subprocess
import tempfile


class Prefix:
    def __init__(self, flags):
        self.flags=flags
        self.proc=None
        self.key=None

    def close(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()
            self.proc.stdout.close()
            self.proc.stdin.close()
            self.proc=None
        self.key=None

    def read(self):
        data=bytearray()
        while not data.endswith(b"</prompt>"):
            chunk=os.read(self.proc.stdout.fileno(),65536)
            if not chunk:
                raise ValueError("coqtop exited: "+data.decode(errors="replace")[-2000:])
            data.extend(chunk)
            if len(data)>4*1024*1024:
                raise ValueError("query output too large")
        text=data.decode(errors="replace").rsplit("<prompt>",1)[0]
        if re.search(r"(?m)^Error:",text):
            raise ValueError(text[-3000:])
        return text.strip()

    def run(self,key,source,commands,cache):
        reuse=cache and self.key==key and self.proc is not None
        try:
            if not reuse:
                self.close()
                with tempfile.TemporaryDirectory() as d:
                    path=Path(d)/"Prefix.v"
                    path.write_text(source)
                    self.proc=subprocess.Popen(
                        ["coqtop","-q","-emacs",*self.flags,"-l",str(path)],
                        stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                        cwd="/tmp")
                    self.read()
                self.key=key
            out=[]
            for command in commands:
                self.proc.stdin.write((command+".\n").encode())
                self.proc.stdin.flush()
                out.append(self.read())
            if not cache:
                self.close()
            return dict(ok=True,checked=0,modules=1,reuse=int(reuse),output="\n".join(out)[-10000:])
        except BaseException:
            self.close()
            raise
