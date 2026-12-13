"""Exact, native audit evidence; stdout is never a completion handshake.

Version 3 adds per-target direct named-theorem dependencies extracted from
Isabelle's Thm_Deps.thm_deps.
Version 4 adds per-theorem Isabelle-elaborated proposition signatures
(prop_digest, concl_head, prem_count, consts, types) extracted from
Thm.full_prop_of during native audit.
Historical version 2 and version 3 receipts remain valid for read-only replay.
"""
import hashlib
import re
import xml.etree.ElementTree as ET


PROTOCOL_V2 = 'audited-batch-worker-v2'
PROTOCOL_V3 = 'audited-batch-worker-v3'
PROTOCOL = 'audited-batch-worker-v4'

_PROP_DIGEST_RE = re.compile(r'^isabelle-term-yxml-sha1:[0-9a-f]{40}$')


def _parse_v3_dependencies(part, names):
    if part is None or part.attrib or any(x.tag != 'target' for x in part):
        raise ValueError('native batch audit dependencies container malformed')
    if [x.attrib.get('name') for x in part] != list(names):
        raise ValueError('native batch audit dependency targets mismatch')
    by_target = {}
    for target in part:
        if set(target.attrib) != {'name', 'exported'} or (target.text or '').strip():
            raise ValueError('native batch audit target attributes mismatch')
        name = target.attrib['name']
        exported = target.attrib['exported']
        if not name or not exported:
            raise ValueError('native batch audit target lacks identity')
        rows = []
        seen = set()
        for dep in target:
            if (dep.tag != 'dep' or set(dep.attrib) != {'canonical_name', 'fact_index'}
                    or len(dep) or (dep.text or '').strip()):
                raise ValueError('native batch audit dependency entry malformed')
            canonical = dep.attrib['canonical_name']
            raw_index = dep.attrib['fact_index']
            if not canonical or not raw_index.isdigit():
                raise ValueError('native batch audit dependency attributes invalid')
            index = int(raw_index)
            key = (canonical, index)
            if key not in seen:
                seen.add(key)
                rows.append({'canonical_name': canonical, 'fact_index': index})
        by_target[name] = {
            'exported_name': exported,
            'status': 'audited_nonempty' if rows else 'audited_empty',
            'dependencies': rows,
        }
    return by_target


def _parse_v4_signatures(part, names):
    if part is None or part.attrib or any(x.tag != 'target' for x in part):
        raise ValueError('native batch audit signatures container malformed')
    if [x.attrib.get('name') for x in part] != list(names):
        raise ValueError('native batch audit signature targets mismatch')
    by_target = {}
    for target in part:
        if set(target.attrib) != {'name', 'exported'} or (target.text or '').strip():
            raise ValueError('native batch audit signature target attributes mismatch')
        name = target.attrib['name']
        exported = target.attrib['exported']
        if not name or not exported or not len(target):
            raise ValueError('native batch audit signature target lacks theorems')
        thms = []
        for expected_idx, thm_el in enumerate(target):
            if (thm_el.tag != 'thm'
                    or set(thm_el.attrib) != {'index', 'prop_digest', 'concl_head', 'prem_count'}
                    or (thm_el.text or '').strip()):
                raise ValueError('native batch audit theorem signature malformed')
            raw_idx = thm_el.attrib['index']
            prop_digest = thm_el.attrib['prop_digest']
            concl_head = thm_el.attrib['concl_head']
            raw_prems = thm_el.attrib['prem_count']
            if (not raw_idx.isdigit() or int(raw_idx) != expected_idx
                    or not _PROP_DIGEST_RE.match(prop_digest)
                    or not raw_prems.isdigit()):
                raise ValueError('native batch audit theorem signature attributes invalid')
            consts = []
            types = []
            for item in thm_el:
                if item.tag not in {'const', 'type'} or set(item.attrib) != {'name'} or len(item) or (item.text or '').strip():
                    raise ValueError('native batch audit signature item malformed')
                item_name = item.attrib['name']
                if not item_name:
                    raise ValueError('native batch audit signature item name empty')
                if item.tag == 'const':
                    consts.append(item_name)
                else:
                    types.append(item_name)
            thms.append({
                'fact_index': expected_idx,
                'prop_digest': prop_digest,
                'concl_head': concl_head,
                'prem_count': int(raw_prems),
                'consts': consts,
                'types': types,
                'feature_source': 'isabelle_elaborated_v4',
            })
        by_target[name] = {
            'exported_name': exported,
            'feature_source': 'isabelle_elaborated_v4',
            'thms': thms,
        }
    return by_target


def validate_native_audit(check, *, prefix, delta, names, imports, label,
                          expected_version=None):
    content = check.get('audit_content')
    if (not isinstance(content, str)
            or hashlib.sha256(content.encode()).hexdigest() != check.get('audit_sha256')):
        raise ValueError('native batch audit missing or bytes mismatch')
    try:
        root = ET.fromstring(content)
    except ET.ParseError as error:
        raise ValueError('native batch audit is malformed XML') from error
    request = check.get('request_id')
    worker = check.get('worker')
    version = root.attrib.get('version') if root.tag == 'batch_audit' else None
    if (not isinstance(request, int) or isinstance(request, bool) or request < 1
            or not isinstance(worker, str) or not worker
            or version not in {'2', '3', '4'}
            or (expected_version is not None and version != expected_version)
            or root.attrib != {
                'version': version, 'worker': worker,
                'request': str(request), 'theory': label}):
        raise ValueError('native batch audit request/worker/theory mismatch')
    expected_tags = {
        '2': ['prefix', 'delta', 'imports', 'facts'],
        '3': ['prefix', 'delta', 'imports', 'facts', 'dependencies'],
        '4': ['prefix', 'delta', 'imports', 'facts', 'dependencies', 'signatures'],
    }[version]
    if [x.tag for x in root] != expected_tags:
        raise ValueError('native batch audit fields mismatch')
    for name, expected in [('prefix', prefix), ('delta', delta)]:
        part = root.find(name)
        if part.attrib or len(part) or (part.text or '') != expected:
            raise ValueError('native batch audit ' + name + ' differs from candidate')
    for name, tag, expected in [('imports', 'import', imports), ('facts', 'fact', names)]:
        part = root.find(name)
        if (part.attrib or any(x.tag != tag or x.attrib or len(x) for x in part)
                or [x.text or '' for x in part] != list(expected)):
            raise ValueError('native batch audit ' + name + ' mismatch')
    if version == '2':
        return {
            'version': '2',
            'dependency_status': 'uncollected',
            'signature_status': 'uncollected',
            'fact_dependencies': {
                name: {'exported_name': None, 'status': 'uncollected', 'dependencies': None}
                for name in names
            },
            'fact_signatures': {
                name: {'exported_name': None, 'feature_source': 'uncollected', 'thms': []}
                for name in names
            },
        }
    deps = _parse_v3_dependencies(root.find('dependencies'), names)
    if version == '3':
        return {
            'version': '3',
            'dependency_status': 'audited',
            'signature_status': 'uncollected',
            'fact_dependencies': deps,
            'fact_signatures': {
                name: {
                    'exported_name': deps[name]['exported_name'],
                    'feature_source': 'uncollected',
                    'thms': [],
                }
                for name in names
            },
        }
    sigs = _parse_v4_signatures(root.find('signatures'), names)
    for name in names:
        if sigs[name]['exported_name'] != deps[name]['exported_name']:
            raise ValueError('native batch audit exported_name mismatch between dependencies and signatures')
    return {
        'version': '4',
        'dependency_status': 'audited',
        'signature_status': 'audited',
        'fact_dependencies': deps,
        'fact_signatures': sigs,
    }
