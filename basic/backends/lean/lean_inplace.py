"""Lean module backend. Compiler outputs live only for one worker session."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import sys

TASK = Path('/task')
BASE = Path('ProofLib/X86/Lowering')
PREFIX = 'ProofLib.X86.Lowering.'
PACKAGE = Path('/deps/ProofLib/X86/ProofLib/X86')
ALLOWED = {'propext', 'Classical.choice', 'Quot.sound'}
FORBIDDEN = re.compile(r'\b(sorry|admit|axiom|unsafe|run_tac|run_cmd|initialize|elab|macro|syntax|native_decide|set_option|import)\b|(?m:^[ \t]*#)')
MODULE_BATCH = True


def normalize(batch):
    return {k:dict(proof=v, imports=[], aux='') if isinstance(v,str) else v
            for k,v in batch.items()}


def render(spec, ordered, target=None, query='', task=TASK):
    files = {}
    for f, digest in spec['templates'].items():
        b=(task/BASE/f).read_bytes()
        if hashlib.sha256(b).hexdigest()!=digest:
            raise ValueError('changed template '+f)
        files[f[:-5]]=b.decode()
    by_id={g['id']:g for g in spec['contracts']}
    edits={m:[] for m in files}
    if query:
        if not target or not re.fullmatch(r'#(?:print|check|reduce) [^\n;#]+',query.strip()):
            raise ValueError('raw requires ID and one #print, #check or #reduce')
        g=by_id[target]
        m=g['file'][:-5]
        start=sum(map(len,files[m].splitlines(True)[:g['line']-1]))
        edits[m].append((start,start,query.strip()+'\n'))
    for row,item in ordered:
        key=row['id']
        g=by_id[key]
        m=g['file'][:-5]
        text=files[m]
        proof=item['proof']
        aux=item['aux']
        if FORBIDDEN.search(proof) or FORBIDDEN.search(aux):
            raise ValueError('unsupported command or placeholder in '+key)
        if aux:
            pos=sum(map(len,text.splitlines(True)[:g['line']-1]))
            edits[m].append((pos,pos,aux.rstrip()+'\n'))
        needle=':= by sorry /- '+key+' -/'
        pos=text.index(needle)
        body=proof if proof.startswith((':=','|','where')) else ':= '+proof
        edits[m].append((pos,pos+len(needle),body))
    for m,changes in edits.items():
        for start,end,new in sorted(changes,reverse=True):
            files[m]=files[m][:start]+new+files[m][end:]
    return files


def sources(spec,ordered):
    return {str(BASE/(m+'.lean')):s for m,s in render(spec,ordered).items()}


class Worker:
    def __init__(self,spec):
        self.spec=spec
        self.ref={r['id']:r for r in map(json.loads,Path('/baseline.jsonl').read_text().splitlines())}
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.out=self.root/BASE
        self.out.mkdir(parents=True)
        (self.root/'ProofLib/Core').symlink_to('/deps/ProofLib/Core/ProofLib/Core')
        for p in PACKAGE.iterdir():
            if p.name!='Lowering':
                (self.out.parent/p.name).symlink_to(p)
        self.env=dict(os.environ,LEAN_PATH=str(self.root)+':/deps/AsmCore:/deps/X86:/deps/ProofLib/Core')
        self.keys={}
        self.previous=None

    def close(self):
        self.tmp.cleanup()

    def command(self,args):
        p=subprocess.Popen(args,cwd=self.root,env=self.env,stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT,text=True,start_new_session=True)
        try:
            text=p.communicate()[0]
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        log='\n'.join(l for l in text.splitlines() if 'warning: declaration uses `sorry`' not in l)
        if p.returncode:
            # Keep the first actual compiler error even if a long linter trace follows.
            first = re.search(r"(?m)^.*?: error(?:\([^)]*\))?:.*$",log)
            if first:
                log = log[first.start():]
            raise ValueError(log[:12000] or 'Lean exited '+str(p.returncode))
        if '-o' in args:
            warning = re.search(r"(?m)^.*?: warning(?:\([^)]*\))?:.*$",log)
            if warning:
                raise ValueError("warning rejected: "+log[warning.start():][:4000])
        return log

    def run(self,ordered,query='',cache=True,target=None,full=False):
        try:
            return self._run(ordered,query,cache,target,full)
        except ValueError as exc:
            # Some public structures have a private constructor hidden at import.
            # Only offer the type as an explicitly labelled fallback for raw queries.
            m=re.fullmatch(r"#print\s+([\w.]+)",query.strip())
            if not (m and "Unknown constant" in str(exc) and "_flat_ctor" in str(exc)):
                raise
            alt="#check "+m[1]
            result=self._run(ordered,alt,cache,target,full)
            return dict(result, fallback=alt, diagnostic=str(exc), query_complete=False)

    def _run(self,ordered,query,cache,target,full):
        spec=self.spec
        data=render(spec,ordered,target,query)
        rows=[g for g,_ in ordered]
        changed={g['file'][:-5] for g in rows}
        if target:
            changed.add(next(g['file'][:-5] for g in spec['contracts'] if g['id']==target))
        signature=hashlib.sha256(json.dumps([ordered,query,target,full],sort_keys=True).encode()).digest()
        if cache and self.previous and signature==self.previous[0]:
            return dict(self.previous[1],reuse=len(changed))
        self.previous=None
        dirty=set()
        needed=set(changed)
        for m in reversed(spec['order']):
            if m in needed:
                needed.update(spec['imports'][m])
        hits=0
        messages=[]
        # A changed provider invalidates all intermediate imports in the requested closure.
        for m in spec['order']:
            if m in changed or dirty.intersection(spec['imports'][m]):
                dirty.add(m)
            compile_here=full or (m in needed and m in dirty)
            tag=(hashlib.sha256(data[m].encode()).digest() if compile_here else None)
            key=(tag,tuple(self.keys[d] for d in spec['imports'][m])) if compile_here else None
            if m in self.keys and key==self.keys[m] and (not compile_here or cache):
                hits+=int(compile_here)
                continue
            # Remove only artifacts owned by this disposable session.
            self.keys.pop(m,None)
            for p in self.out.glob(m+'.*'):
                p.unlink()
            if not compile_here:
                for p in (PACKAGE/'Lowering').glob(m+'.*'):
                    (self.out/p.name).symlink_to(p)
            else:
                (self.out/(m+'.lean')).write_text(data[m])
                args=['lean','-j4','-DautoImplicit=false','-DrelaxedAutoImplicit=false']
                if full:
                    args.append('-DwarningAsError=true')
                messages.append(self.command(args+['-o',str(BASE/(m+'.olean')),str(BASE/(m+'.lean'))]))
            self.keys[m]=key
        if rows:
            manifest=self.root/'goals.json'
            manifest.write_text(json.dumps(dict(contracts=rows)))
            roots=[PREFIX+m for m in spec['order'] if m in changed]
            raw=self.command(['lean','-j3','--run','/basic/Census.lean',str(manifest),*roots])
            facts={r['id']:r for r in map(json.loads,raw.splitlines())}
            if facts.keys()!={g['id'] for g in rows}:
                raise ValueError('incomplete audit')
            for k,v in facts.items():
                if any(v[f]!=self.ref[k][f] for f in ('type','decl')):
                    raise ValueError('changed declaration '+k)
                extra=set(v['axioms'])-ALLOWED
                if extra:
                    raise ValueError(f'{k}: unproved dependency or forbidden axiom {sorted(extra)}')
        if full:
            # Constrain replay to the rebuilt data set. Avoid replaying the toolchain.
            self.env['LEAN_NUM_THREADS']='2'
            replay=self.command(['leanchecker','-v',PREFIX.rstrip('.')])
            modules={line.split()[-1] for line in replay.splitlines() if line.startswith('replaying ')}
            if modules!={PREFIX+m for m in spec['order']}:
                raise ValueError('incomplete kernel replay')
            print('leanchecker replayed',len(modules),'modules',file=sys.stderr)
        result=dict(ok=True,reuse=hits,checked=len(rows),log='\n'.join(filter(None,messages))[-4000:])
        if cache:
            self.previous=(signature,result)
        return result


def compile_modules(spec,ordered):
    worker=Worker(spec)
    try:
        return worker.run(ordered,cache=False,full=len(ordered)==len(spec['contracts']))
    finally:
        worker.close()


FORMAT = 'in-place-term-v1'


def header(name):
    return "-- "+name


def probe_options(target, diagnostic):
    return dict(target=target)
