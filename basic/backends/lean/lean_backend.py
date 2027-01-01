"""Lean RPC, reusable environment prefixes and separate module compilation."""
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


class Worker:
    def __init__(self, spec):
        self.spec = spec
        self.p = subprocess.Popen(['lean','-j2','--run',HERE/'Worker.lean',*spec['imports']],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        if self.p.stdout.readline().strip() != 'READY':
            self.close()
            raise RuntimeError('Lean worker failed to initialize')

    def close(self):
        self.p.kill()
        self.p.wait()

    def run(self, ordered, query='', cache=True):
        items = []
        for g, item in ordered:
            for text in [item['aux'], item['proof']]:
                if re.search(r'\b(sorry|admit|axiom|unsafe|run_tac|run_cmd|initialize|elab|macro|syntax|native_decide|set_option|notation|infix|prefix|postfix|import)\b|#', text):
                    raise ValueError('unsupported declaration or tactic')
            items.append(dict(name=g['name'],statement=g['statement'],aux=item['aux'],proof=item['proof']))
        if query and not all(re.fullmatch(r'\s*#(?:check|print|reduce)\s+[^#;]+',line)
                             for line in query.strip().splitlines()):
            raise ValueError('expected #check, #print or #reduce')
        self.p.stdin.write(json.dumps(dict(items=items,query=query,cache=cache))+'\n')
        self.p.stdin.flush()
        res=json.loads(self.p.stdout.readline())
        if not res['ok']:
            raise ValueError(res['log'])
        return res


def sources(spec, ordered):
    result={}
    for g, item in ordered:
        imports=spec['imports']+['Goal_'+k for k in item['imports']]
        result['Goal_'+g['id']]=''.join('import '+d+'\n' for d in imports)+item['aux']+'\n'+g['statement']+' := '+item['proof']+'\n'
    return result


def compile_modules(spec, ordered):
    with tempfile.TemporaryDirectory() as d:
        for mod, src in sources(spec,ordered).items():
            (Path(d)/(mod+'.lean')).write_text(src)
            subprocess.run(['lean','-j2','-o',mod+'.olean',mod+'.lean'],cwd=d,check=True,
                           env=dict(os.environ,LEAN_PATH=os.environ.get('LEAN_PATH','')+':.'))
        subprocess.run(['lean','-j2','--run',HERE/'Audit.lean',*spec['imports']],cwd=d,
                       input=json.dumps([g for g,_ in ordered])+'\n',text=True,check=True)


FORMAT = None


def header(name):
    return "-- "+name


def probe_options(target, diagnostic):
    return dict(target=target)
