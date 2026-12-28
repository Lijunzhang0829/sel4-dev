"""Prove each older statement covered by a newer one-way candidate on the actual citation set."""
from sites import RUN, ASSETS, records, native, ci, Path, FORBID, tempfile, hashlib, json, write, re
from outcomes import load

def main():
    _,sel,contents,scopes,_,submitted,pub,events=ci.read()
    lm,_=records(contents)
    data=[r for r in load('opportunities') if r['newer']==r['unique']=='1' and r['relation']!='mutual']
    with tempfile.TemporaryDirectory() as tmp:
        dst=Path(tmp)/'samples'
        dst.mkdir()
        ids=[]
        def put(id_,sample):
            assert not FORBID.search(sample)
            ids.append(id_)
            (dst/(id_+'.input')).write_text(sample)
            return hashlib.sha256(sample.encode()).hexdigest()
        seen={}
        for r in data:
            a=(r['provider'],r['name'])
            b=(r['other'],r['alternative'])
            if (a,b) not in seen:
                label='pair%02d'%len(seen)
                # Same direct action across pairs. An Isar assumes block supplies its facts.
                assumptions='[OF assms]' if re.search(r'\bassumes\b',lm[a][0]) else ''
                proof='by (rule '+b[1]+assumptions+'; assumption)\n'
                prefix=''
                if b==('c0268','gf_get_ntfn'):
                    # This provider uses a local read rule, which itself
                    # uses a published lookup fact from its import closure.
                    dep,=[q for q,n in lm if n=='delta_lookup_before' and q in scopes[b[0]]]
                    prefix=lm[dep,'delta_lookup_before'][1]+sel['c0268']['aux'].split('lemma gf_set:')[0]
                    assert 'lemma gf_get:' in prefix
                code='1'+prefix+lm[b][1]+'\1'+lm[a][0]+proof
                assert pub[a[0]]<pub[b[0]]<submitted[r['target']]['utc_ns']
                seen[a,b]=label,put(label,code)
            r['trial'],r['fingerprint']=seen[a,b]
        # Additional sites, one where the general theorem was not published at draft time.
        samples=[]
        finished={e['probe_id'] for e in map(json.loads,open(RUN/'log/timeline.jsonl'))
                  if e['event_type']=='probe_finished' and e['status']=='finished'}
        for code,old,new in [('38d44a','csc_lookup','cst_lookup'),('6e0814','csc_lookup','cst_lookup'),
                              ('4ba22e','alpha_irq_bind','bi_bind'),('839568','alpha_irq_bind','bi_bind')]:
            e,=[e for e in events if e['event_type']=='probe_queued' and e['probe_id'].startswith(code)]
            pid=e['probe_id']
            t=e['logical_target']
            parts,body=ci.read_request(e)
            ctx=(RUN/'work/state'/e['lane']/pid/'input').read_bytes()[33:34]
            assert not parts and ctx==b'1' and pid in finished and new not in body
            other,=[r['other'] for r in data if (r['target'],r['name'],r['alternative'])==(t,old,new)]
            outer='context begin interpretation Arch .\n'
            start='1'+(outer+'\1' if body.startswith(outer) else '')
            body=body.removeprefix(outer)
            added=start+lm[other,new][1]+'\1'
            uses=list(ci.references(body,{old}))
            assert uses
            mod=body
            for q,n,i,_ in reversed(uses):
                assert not q and body[i:i+len(old)]==old
                line=ci.normalize(body.splitlines()[body.count('\n',0,i)])
                assert line in ci.normalize(sel[t]['aux'])
                mod=mod[:i]+new+mod[i+len(old):]
            samples.append(dict(target=t,probe=pid,original=old,alternative=new,sites=len(uses),
                published_before_probe_s=round((e['utc_ns']-pub[other])/1e9,2),
                hashes=[put(code+'-'+mode,source) for mode,source in
                        [('orig',start+body),('add',added+body),('swap',added+mod)]]))
        (dst/'index').write_text('\n'.join(ids)+'\n')
        native.HERE=Path(native.__file__).resolve().parent
        log=Path(tmp)/'controls.log'
        native.invoke(ASSETS,RUN,dst,log,validate=True)
        text=log.read_text()
    res={k:v for k,v in re.findall(r'(?m)^PM_VALIDATE (\S+) (\S+) ',text)}
    assert set(ids)==res.keys()
    for r in data:r['result']=res[r['trial']]
    for r in samples:
        r['outcomes']={k:res[r['probe'][:6]+'-'+k] for k in ('orig','add','swap')}
    write('strict-proofs',data)
    result=dict(image=native.IMAGE,pairs=len(seen),references=len({(r['target'],r['provider'],r['name']) for r in data}),
                samples=samples,results=res,reasons=re.findall(r'(?m)^PM_REASON .*$',text))
    (ci.HERE/'strict.json').write_text(json.dumps(result,indent=2)+'\n')
    print(res,result['reasons'])

if __name__=='__main__':
    main()
