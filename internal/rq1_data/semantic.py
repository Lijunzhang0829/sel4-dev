"""Build semantic sources exclusively from the frozen public templates."""
from pathlib import Path
import re, json, shutil, sys
from prepare import OUT, ROOT, save, sha, check

def syntax(s):
    s=s.replace(r"(op \<and>)",r"(\<and>)")
    while '(*' in s:
        s,n=re.subn(r'\(\*(?:(?!\(\*|\*\)).)*\*\)',' ',s,flags=re.S)
        check(n,'unbalanced comments')
    return re.sub(r'\\<comment>\s*"[^"]*"','',s)

def port(p,s):
    if p.stem in ('OG_Syntax','OG_Bare'):
        s=s.replace('end;\n\\<close>','end\n\\<close>')

    if p.stem=='OG_Tactics':
        s=s.split('ML \\<open>')[0].replace(' "../../lib/Cache_Tactics"','')+'\nend\n'
    if 'verif' in p.parts:
        s=syntax(s)
        s=s.replace('"../lib/Rule_By_Method"','Main')
        s=re.sub(r'  "\.\./lib/(subgoal_focus/Subgoal_Methods|Eisbach_Methods)"','',s)
        s=re.sub(r'(?ms)^(?:lemmas|thm) .*?(?=\n\n|\Z)','',s)
        if p.stem.endswith('_tactic'):
            s=s.split('ML \\<open>')[0]+'end\n'
    s=s.replace('using initial_invariant\n\nby auto','by (rule exI[where x=s0], simp add: atomic_step_invariant_def sp_subset_def s0_def)')
    s=re.sub('(?ms)^interpretation (Policy_properties|Inst):.*?^by auto','',s)
    return s

def build(name):
    check(name in ("cisc","echronos"),name)
    src=OUT/name
    dst=ROOT/'semantic'/name
    base=dst/'base'
    test=dst/'test'
    for folder in [base,test]:
        if folder.exists(): shutil.rmtree(folder)
        folder.mkdir(parents=True)
    rows=json.loads((src/'benchmark.json').read_bytes())['contracts']
    manifest=json.loads((ROOT/'evidence/manifest.json').read_bytes())
    for p in src.rglob('*'):
        if p.is_file(): check(sha(p)==manifest[str(p.relative_to(OUT))],p)
    for p in sorted((src/'tree').rglob('*.thy')):
        rel=p.relative_to(src/'tree')
        if 'lib' in rel.parts and 'Hoare_Parallel' not in rel.parts: continue
        s=p.read_text()
        for r in rows:
            if r['file']!=str(rel): continue
            marker=r['statement']+'\n\n(* RQ1 '+r['id']+' *)'
            check(s.count(marker)==1,r['id'])
            pre,suf=s.split(marker)
            if name=='echronos': r['statement']=syntax(r['statement'])
            ctx=re.findall(r'(?m)^locale (\w+)',pre)
            r['context']=['context '+ctx[-1]+' begin'] if ctx and pre.rfind('\nbegin')>pre.rfind('\nend') else []
            r['import']='Semantic_Base.'+p.stem
            if r['id']=='t0051' and name=='cisc':
                r['requires']=['t0050']
                r['after_proof']=pre[pre.index('interpretation Inst:'):].strip()
            s=pre+suf
        s=port(rel,s)
        check('(* RQ1' not in s and not re.search(r'(?m)^\s*(sorry|oops|skip_proof)\b',s),p)
        dest=base/rel
        dest.parent.mkdir(exist_ok=True,parents=True)
        dest.write_text(s)
    if name=='cisc':
        root=(src/'tree/ROOT').read_text().replace('"CISC-Kernel"','Semantic_Base')
        last='Link_separation_kernel_model_to_CISK'
    else:
        root='session Semantic_Base = HOL +\n  directories "verif" "lib/Hoare_Parallel"\n  theories\n    "verif/EChronos_arm_sched_prop_bare_proof"\n'
        last='EChronos_arm_sched_prop_bare_proof'
    (base/'ROOT').write_text(root+'    Semantic_Root\n')
    (base/'Semantic_Root.thy').write_text(f'theory Semantic_Root imports {last} begin\nend\n')
    save(dst/'contracts.json',dict(contracts=rows))
    proof_control='atomic_step_invariant_def' if name=='cisc' else 'user0_def'
    (test/'Control.thy').write_text('theory Control imports "Semantic_Base.Semantic_Root" begin\n'
        + 'thm '+proof_control+'\nend\n')
    tests=['Control']
    for imp in sorted({r['import'] for r in rows}):
        title='Check_'+imp.split('.')[-1]
        tests.append(title)
        lines=[f'theory {title} imports "{imp}" begin']
        bindings=[]
        for r in rows:
            if r['import']!=imp: continue
            m=re.match(r'\w+\s+([^\s:\["]+)\s*(?:\[|:)',r['statement'])
            if m:
                ns=[imp.split('.')[-1]]+[ctx.split()[1] for ctx in r['context']]
                bindings.append('.'.join(ns+[m[1]]))
        lines.extend([r'ML \<open>', 'let val facts = Global_Theory.facts_of @{theory}',
                      'in List.app (fn n => if Facts.defined facts n then error ("Target leaked: " ^ n) else ())',
                      json.dumps(bindings).replace(r'\\',r'\092'),r'end \<close>'])
        for r in rows:
            if r['import']!=imp: continue
            if 'requires' in r:
                # Scoped parsing fixture only. Never export this assumption to the parent.
                premise=next(t for t in rows if t['id']=='t0050')['statement'].split('shows',1)[1]
                lines.extend(['context assumes CISK_proof_obligations_satisfied: '+premise+' begin',
                              r['after_proof'],r['statement'],'oops','end'])
                continue
            lines.extend([*r['context'],r['statement'],'oops',*['end']*len(r['context'])])
        (test/(title+'.thy')).write_text('\n'.join(lines+['end','']))
    (test/'ROOT').write_text('session Check = Semantic_Base +\n  theories\n    '+'\n    '.join(tests)+'\n')

if __name__=='__main__': build(sys.argv[1])
