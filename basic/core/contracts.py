"""Checker-neutral ordering. Unfilled roots are allowed only for rendering."""
def dependencies(goals, entries, roots, *, unfilled=False):
    active, seen, order = set(), set(), []

    def visit(key):
        if key in seen:
            return
        if key not in goals:
            raise ValueError(f'unknown contract {key}')
        if key in active:
            raise ValueError(f'cyclic import at {key}')
        active.add(key)
        if key in entries:
            for dep in entries[key]['imports']:
                if dep not in entries:
                    raise ValueError(f'missing selected dependency {dep}')
                visit(dep)
        elif not unfilled:
            raise ValueError(f'missing contract {key}')
        active.remove(key)
        seen.add(key)
        order.append(key)

    for key in roots:
        visit(key)
    if not order:
        raise ValueError('no selected proofs')
    return order


def plan(spec, batch):
    goals = {r['id']: r for r in spec['contracts']}
    if len(goals) != len(spec['contracts']):
        raise ValueError('duplicate goal')
    for k,item in batch.items():
        if (not isinstance(item,dict) or set(item) != {'proof','aux','imports'}
                or not isinstance(item['imports'],list)
                or not all(isinstance(x,str) for x in item['imports'])
                or len(item['imports'])!=len(set(item['imports']))
                or not isinstance(item['aux'],str) or not isinstance(item['proof'],str)
                or not item['proof'].strip()):
            raise ValueError('invalid submission: '+k)
    return [(goals[k],batch[k]) for k in dependencies(goals,batch,sorted(batch))]
