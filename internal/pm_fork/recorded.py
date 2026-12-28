"""Opt-in internal adapter for loading only the last recorded Resident closure.

Install two small, fail-closed hooks into the *private copy*. All v5 source,
check-batch, heap, replay, Probe and timing checks remain in use. The immutable
selection is unchanged. The receipt describes only the actually warmed subset.
"""
from .store import digest, require
from regen.v5.work.pmtrace import fingerprint


def scope(summary, selected):
    residents = summary['residents']
    require(len(residents)==1 and 'service.json' in residents,
            'Recorded mode needs one primary Resident. Use full mode for other topologies')
    resident = residents['service.json']
    versions = resident['versions']
    require(versions and versions.items() <= summary['versions'].items()
            and resident['pinned'].items() <= versions.items(), 'Stale or empty Resident')
    require(all(set(selected[k]['imports']) <= versions.keys() for k in versions),
            'Resident dependencies not closed')
    libraries = sorted({'Library_'+fingerprint(lib) for k in versions for lib in selected[k].get('libraries',[])})
    heaps = {i: h for i,h in summary['heaps'].items() if i == resident['checkpoint']}
    require(not resident['pinned'] or any(h['compatible'] for h in heaps.values()),
            'Pinned heap unavailable')
    return dict(summary, selected=len(versions), versions=versions, libraries=libraries,
                selection_hash=fingerprint(versions), heaps=heaps)


# Patches are idempotent across a sequence of paused forks. An unfamiliar
# launcher fails staging instead of silently warming a different context.
LOAD_ANCHOR = '    _, ordered = inv.sources(selected, sorted(selected))'
LOAD = '''    if 'internal_resident' in cp:
        plan = cp['internal_resident']
        selected = {k: selected[k] for k in plan['ids']}
        check(all(set(v['imports']) <= selected.keys() for v in selected.values()),
              'Internal Resident is not dependency closed')
        # Do not introduce a new set of pinned theories into this lane.
        index = cp['recovery']
        index['heaps'] = {k: v for k, v in index.get('heaps', {}).items() if k == plan['checkpoint']}
'''
VERIFY = '''    if 'internal_resident' in previous:
        plan = previous['internal_resident']
        if (receipt['selection_hash'] != plan['selection_hash'] or
                receipt['libraries'] != plan['libraries'] or receipt['heap'] != plan['checkpoint']):
            raise ValueError('Wrong internal Resident closure')
        receipt['scope'] = 'internal-recorded'
        receipt['selected_total'] = previous['verified_targets']
        previous = dict(previous, verified_targets=len(plan['ids']))
'''


def install(stage, files, changes, summary, selected):
    wanted = scope(summary,selected)
    for name, anchor, addition in [('load.py',LOAD_ANCHOR,LOAD),
                                   ('start.py','def verify_receipt(previous,receipt):\n',VERIFY)]:
        path = 'task/prewarm/'+name
        p = stage/path
        require(p.is_file() and p.resolve()==p, 'Expected an isolated prewarm launcher')
        text = p.read_text()
        require(text.count(anchor)==1, 'Unsupported v5 prewarm version')
        if addition not in text:
            patched = addition+anchor if name=='load.py' else anchor+addition
            data = text.replace(anchor,patched)
            compile(data,path,'exec')
            p.write_text(data)
            files[path] = digest(p.read_bytes())
            if path not in changes:
                changes.append(path)
    # Upstream verifies reconstruction.selected_targets against the receipt.
    # The selection itself and resume.verified_targets keep the full count.
    path = 'task/prewarm/start.py'
    p = stage/path
    text = p.read_text()
    mark = "        verify_receipt(previous,receipt)\n"
    hook = ("        if receipt.get('scope') == 'internal-recorded':\n"
            "            info.update(selected_targets=receipt['targets'], selected_total=previous['verified_targets'])\n")
    require(text.count(mark)==1, 'Unsupported prewarm accounting')
    if hook not in text:
        text = text.replace(mark,mark+hook)
        compile(text,path,'exec')
        p.write_text(text)
        files[path] = digest(p.read_bytes())
        if path not in changes:
            changes.append(path)
    return dict(ids=sorted(wanted['versions']),selection_hash=wanted['selection_hash'],
                checkpoint=summary['residents']['service.json']['checkpoint'],
                libraries=len(wanted['libraries']))
