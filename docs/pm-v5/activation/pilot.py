"""Frozen one-binding interventions on real Refine exploration requests."""
import csv
import json
import re
import sys
import time
import tempfile
import hashlib
from collections import Counter,defaultdict
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/'substitution'))
import citations as c
import assumptions as aa
from exposure import outputs
import typed as ty
from local_evidence import read_request
native=ty.native
native.HERE=HERE
ROOT=c.ROOT
ARCH="context begin interpretation Arch .\n"
BLOCK=re.compile(r'(?ms)^[ \t]*context\b(?P<content>.*?)\bbegin\b')
BIND=re.compile(r"(?<![\w'])\b(assumes|and)\s+([\w']+)\s*:")
sha=lambda s: hashlib.sha256(s.encode()).hexdigest()


def write(name,data):
    with (HERE/(name+'.csv')).open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(data[0]),lineterminator='\n')
        w.writeheader()
        w.writerows(data)


def candidates(text):
    """Keep command offsets intact. Drop a single complete labelled assumption."""
    code=c.mask_syntax(text)[0]
    for block in BLOCK.finditer(code):
        section=block['content']
        if not section.strip().startswith('assumes'): continue
        base=block.start('content')
        binds=list(BIND.finditer(section))
        if not binds or section[:binds[0].start()].strip(): continue
        for i,m in enumerate(binds):
            n=m[2]
            start=base+m.start()
            left=pos=base+m.end()
            values=[]
            while q:=aa.QUOTED.match(text,pos):
                values.append(q[1])
                pos=q.end()
            next_token=base+(binds[i+1].start() if i+1<len(binds) else len(section))
            if not values or pos>next_token or text[pos:next_token].strip():continue
            removal=''
            stop=pos
            if m[1]=='assumes' and i+1<len(binds) and binds[i+1][1]=='and':
                stop=base+binds[i+1].end(1)
                removal='assumes'
            stripped=text[:start]+removal+'\n'*text[start:stop].count('\n')+text[stop:]
            yield dict(name=n,begin=block.start(),start=start,left=left,right=pos,values=values,
                       first=text.count('\n',0,start)+1,last=text.count('\n',0,pos)+1,
                       context_line=text.count('\n',0,block.start())+1,stripped=stripped,
                       used=any(x[2]>=block.end() for x in c.references(text,{n})))


def catalog(contents,scopes,spec):
    """Static name dependencies for small standalone slices. Missing facts are
    diagnosed by Isabelle. No proof discovery or fallback to a final consumer."""
    blocks={}
    for p,provider in contents.items():
        code,display=c.mask_syntax(provider['aux'],keep_cartouches=True)
        matches=list(c.ab.COMMAND.finditer(code))
        for j,m in enumerate(matches):
            next_pos=matches[j+1].start() if j+1<len(matches) else len(code)
            name=c.ab.WORD.match(code[m.end():next_pos].strip())[0]
            blocks[p,name]=display[m.start():next_pos].strip()+'\n'
        if p in spec:
            blocks[p,spec[p]['name']]=spec[p]['statement']+'\n'+provider['proof']+'\n'
    names=defaultdict(set)
    for p,n in blocks:names[n].add(p)
    def minimal(p,n):
        selected={}
        active=set()
        def visit(k):
            if k in selected or k in active:return
            active.add(k)
            src=blocks[k]
            for word in sorted(set(c.ab.WORD.findall(src))):
                name=word[:-4] if word.endswith('_def') and word not in names else word
                choices=names.get(name,set()) & ({k[0]}|scopes[k[0]])
                if not choices:continue
                if k[0] in choices:visit((k[0],name))
                elif len(choices)==1:visit((next(iter(choices)),name))
            active.remove(k)
            selected[k]=src
        visit((p,n))
        return selected
    return minimal


def prepare():
    cohort,sel,contents,scopes,attached,submit,pub,events=c.read()
    history=(ROOT/'log/timeline.jsonl').read_bytes()
    assert hashlib.sha256(history).hexdigest()==json.loads((c.HERE/'assumptions.json').read_text())['timeline_sha256']
    done={z['probe_id']:z for z in map(json.loads,history.splitlines()) if z['event_type']=='probe_finished'}
    spec={s['id']:s for s in json.loads((ROOT/'task/benchmark.json').read_bytes())['contracts']}
    lm,defs=ty.records(contents)
    st,_=c.statements(contents)
    minimal=catalog(contents,scopes,spec)
    # Recover the earliest complete displayed lemma header per *thread*,
    # strictly after publication. Only the time is used by the selector.
    profiles={k:c.normalize(v[0]) for k,v in lm.items()}
    headers=defaultdict(list)
    for k,h in profiles.items():headers[k[1]].append((k,h))
    visible={}
    for thread,ts,call,txt,shows in outputs({e['thread_id'] for e in events if e['event_type']=='probe_queued'},defaultdict(list)):
        text=c.normalize(txt)+' '
        for name in set(re.findall(r"\blemma\s+([\w']+)",text)) & headers.keys():
            for key,h in headers[name]:
                if pub[key[0]]<ts and h+' ' in text:
                    visible.setdefault((thread,key),ts)
    stats=Counter()
    cases=[]
    attempted=set()
    for e in events:
        if e['event_type']!='probe_queued' or e['probe_purpose'] not in ('proof','helper'):continue
        t=e['logical_target']
        pid=e['probe_id']
        result=done[pid]
        parts,b=read_request(e)
        if not re.search(r'\bcontext\s+assumes\b',b):continue
        stats['observed']+=1
        lines=(ROOT/'work'/e['diagnostic']).read_text()
        bad=re.search(r'At command "context" \(line (\d+) of "input"\)',lines)
        failure=result['status']=='error' and bool(bad)
        if failure:stats['context_errors']+=1
        if parts or ty.FORBID.search(b):continue
        if failure:stats['no_prefix_context_errors']+=1
        elif result['status']!='finished' or len(b)>20000:continue
        else:stats['short_completed']+=1
        raw=(ROOT/'work/state'/e['lane']/pid/'input').read_bytes()
        ctx=chr(raw[33])
        assert ctx in '01'
        if failure:
            before=lines.split('At command "context"')[0]
            m=re.findall(r'line (\d+) of "input"',before.split('PROBE_ERROR')[-1])
            err=int(m[0]) if m else 0
        else:
            if t in attempted:continue
            err=0
        viable=[]
        reason='no_binding_at_error_line' if failure else 'no_eligible'
        blocknames=[]
        for cand in candidates(b):
            n=cand['name']
            if failure:
                if cand['context_line']!=int(bad[1]) or not (cand['first']<=err<=cand['last']):continue
                reason='no_unique_published_source'
            elif not cand['used']:continue
            blocknames.append(n)
            keys=[k for k,h in headers[n] if pub[k[0]]<e['utc_ns'] and k[0]!=t]
            if len(keys)!=1:continue
            k,=keys
            p=k[0]
            if t in scopes[p]:continue
            seen=visible.get((e['thread_id'],k),float('inf'))<e['utc_ns']
            try: match=aa.compare(cand['values'],st[k])
            except (ValueError,IndexError,AssertionError):match='unparsed'
            if not failure and (not seen or match not in ('same_body','same_body_with_types','obtains','variable_spelling')):continue
            nodes=minimal(p,n)
            assert all(pub[u]<=pub[p] for u,z in nodes)
            slice_text=''.join(nodes.values())
            if len(slice_text)>24000 or ty.FORBID.search(slice_text):
                reason='oversize_or_unsupported'
                continue
            # Avoid redeclaring a generated name in the consumer's local context.
            own=set(c.DECL.findall(c.mask_syntax(b)[0]))
            if n in own:continue
            viable.append((cand,k,seen,match,nodes,slice_text))
        if not viable and not failure:continue
        label='error' if failure else 'completed'
        if not failure:attempted.add(t)
        info=dict(probe=pid,target=t,agent=e['agent_id'],group=label,high=int(t in cohort['groups']['high_probe']),
                  core=int(t in cohort['groups']['both']),bytes=len(b.encode()),error_line=err,request_hash=e['request_hash'],
                  status=reason,provider='',name='|'.join(blocknames) if failure else '',version='',age_s='',seen='',match='',
                  used='',binding_start='',binding_end='',slice_count='',slice_bytes='',full_bytes='',slice_hash='',
                  source_hash='',drop_hash='',original_hash=sha(b))
        if not viable:
            cases.append((info,ctx,b,None))
            continue
        cand,k,seen,match,nodes,src=viable[0]
        p,n=k
        allp=scopes[p]|{p}
        # Proxy for the uncompressed source bytes of the dependency slice.
        full_bytes=sum(len((contents[j]['aux']+'\n'+(spec[j]['statement']+'\n'+contents[j]['proof']+'\n' if j in sel else '')).encode()) for j in allp)
        info.update(status='paired',provider=p,name=n,version=aa.version(p,contents),age_s=round((e['utc_ns']-pub[p])/1e9,3),
                    seen=int(seen),match=match,used=int(cand['used']),binding_start=cand['first'],binding_end=cand['last'],
                    slice_count=len(nodes),slice_bytes=len(src.encode()),full_bytes=full_bytes,slice_hash=sha(src),
                    source_hash=sha(lm[k][1]),drop_hash=sha(cand['stripped']))
        cases.append((info,ctx,b,(cand,k,nodes,src,lm[k][0])))
    return cases,stats

def save(cases,stats):
    write('probes',[x[0] for x in cases])
    print(stats,Counter((r['group'],r['status']) for r,*_ in cases))
    for r,*_ in cases:
        print(r['target'],r['probe'][:6],r['group'],r['name'],r['seen'],r['slice_count'],r['slice_bytes'],r['match'])
    (HERE/'scope.json').write_text(json.dumps(stats,indent=2)+'\n')

if __name__=='__main__':
    save(*prepare())
