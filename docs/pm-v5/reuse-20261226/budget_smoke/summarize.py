"""Check case pairing and script fingerprints, export the bounded smoke evidence."""
import argparse
from collections import Counter, defaultdict
import csv
from pathlib import Path
from smoke import HERE, read, digest, save, FORBID

UNSOLVED = {'open','deadline','deferred'}


def audit(root, extra):
    cases, confirmed, results, events = (read(root/(key+'.json')) for key in
                                        ('cases','confirmed','decisions','events'))
    expected = {(k,arm,t) for k in cases for t in [100,1000]
                for arm in (['feedback','local','split'] if extra else ['feedback','local'])}
    if extra:
        expected.update((k,'retry',12000) for k in ('alpha_eq_pt','delta_eq_pg','priority'))
    used = {uid+'__reference' for uid in cases}
    def key(row):
        return row['id'],row['arm'],row['limit_ms']
    actions = defaultdict(list)
    for a in events:
        actions[key(a)].append(a)
    assert set(actions)==expected
    for witness, check in confirmed.items():
        data = (root/'confirm'/(witness+'.input')).read_text()
        assert check['input']==digest(data) and check['result']=='theory'
        assert not FORBID.search(data)
        uid = witness.split('__')[0]
        prefix = (root/'inputs'/(uid+'.prefix')).read_text()
        head = (root/'inputs'/(uid+'.head')).read_text().rstrip()
        assert data.startswith('1'+(prefix+chr(1) if prefix else '')+head)
        assert digest(head)==cases[uid]['statement'] and digest(prefix)==cases[uid]['prefix']
    rows = []
    for r in results:
        uid,arm,limit = key(r)
        expected.remove(key(r))
        seq = actions[key(r)]
        plan = ['simp','auto','blast'] if arm=='local' else cases[uid]['plan'][int(arm=='retry'):]
        assert [e['action'] for e in seq]==plan[:len(seq)]
        assert not any(e['outcome']=='closed' for e in seq[:-1])
        win = r['decision'] not in UNSOLVED
        proof = ''
        if win:
            a = seq[-1]
            assert a['outcome']=='closed' and a['action']==r['decision'] and a['elapsed_us']<=limit*1000
            witness = uid+'__'+r['decision']
            proof = confirmed[witness]['input']
            used.add(witness)
            script = 'by '+r['decision']+'\n' if arm=='local' else (root/'inputs'/(uid+'.'+r['decision'])).read_text()
            assert (root/'confirm'/(witness+'.input')).read_text().endswith(
                (root/'inputs'/(uid+'.head')).read_text()+script)
        rows.append(dict(run=root.name,**r,tag=cases[uid]['tag'],target=cases[uid]['target'],
                         name=cases[uid]['local'],source=cases[uid]['source'],visible=cases[uid]['source_in_prefix'],
                         steps=' / '.join('%s %s %d'%(a['action'],a['outcome'],a['action_us']) for a in seq),
                         calls=len(seq),closed=int(win),proof_sha256=proof))
    assert not expected and set(confirmed)==used
    return cases,rows


def summary(rows):
    return dict(n=len(rows),closed=sum(r['closed'] for r in rows),
                within_budget_including_prefix=sum(r['closed'] for r in rows
                    if r['prefix_us']+r['elapsed_us']<=1000*r['limit_ms']),
                first_action_closed=sum(r['closed'] for r in rows if r['calls']==1),
                actions=sum(r['calls'] for r in rows),
                decisions=dict(Counter(r['decision'] for r in rows)),
                body_us=sum(r['elapsed_us'] for r in rows),
                prefix_us=sum(r['prefix_us'] for r in rows))


def main(first, second):
    cases, pilot = audit(first,False)
    same, extended = audit(second,True)
    assert same==cases
    save(HERE/'cases.json',cases)
    with (HERE/'decisions.csv').open('w') as f:
        writer = csv.DictWriter(f,fieldnames=list(pilot[0]),lineterminator='\n')
        writer.writeheader()
        writer.writerows(pilot+extended)
    table = {}
    for name, rows in [('pilot',pilot),('extended',extended)]:
        grouped = defaultdict(list)
        for r in rows:
            grouped[r['arm']+'_'+str(r['limit_ms'])].append(r)
        table[name] = {k:summary(v) for k,v in grouped.items()}
        print(name)
        for k, v in table[name].items():
            print(k, v)
    recovered = {r['id'] for r in extended if r['arm']=='retry'}
    assert recovered=={r['id'] for r in pilot if r['arm']=='feedback' and r['decision']=='deadline'}
    save(HERE/'summary.json',table)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pilot',type=Path)
    parser.add_argument('extended',type=Path)
    args=parser.parse_args()
    main(args.pilot,args.extended)

