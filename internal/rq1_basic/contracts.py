"""Shared checker-neutral submission and dependency checks."""
def plan(spec, batch):
    goals = {r['id']: r for r in spec['contracts']}
    if not batch or len(goals) != len(spec['contracts']):
        raise ValueError('empty batch or duplicate goal')
    done, active, order = set(), set(), []
    def visit(k):
        if k in done:
            return
        if k in active or k not in goals or k not in batch:
            raise ValueError('cycle or missing provider: '+k)
        active.add(k)
        item = batch[k]
        if (set(item) != {'proof','aux','imports'} or not isinstance(item['imports'],list)
                or not all(isinstance(x,str) for x in item['imports'])
                or len(item['imports'])!=len(set(item['imports']))
                or not isinstance(item['aux'],str) or not isinstance(item['proof'],str)
                or not item['proof'].strip()):
            raise ValueError('invalid submission: '+k)
        for dep in item['imports']:
            visit(dep)
        active.remove(k)
        done.add(k)
        order.append(k)
    for key in sorted(batch):
        visit(key)
    return [(goals[k],batch[k]) for k in order]
