"""Extract only sources included in a completed clean build."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from regen.checker._runtime_io import digest
from regen.planning.schema import NAME_RE


def _has_timing_markers(source_text: str) -> bool:
    return 'REGEN_TIMING_START' in source_text or 'REGEN_TIMING_END' in source_text


def export_repository(run, destination, *, allow_legacy=False):
    run = Path(run)
    destination = Path(destination)
    seal = json.loads((run / 'repository-seal.json').read_text())
    checksum = seal.pop('repository_seal')
    build = seal['build']
    sources = build['source_files']
    order = build['theories']
    theories_map = seal.get('theories') or {}
    if (digest(seal) != checksum or build['verdict'] != 'green'
            or build['session'] != 'Generated_Refine' or not order
            or len(set(order)) != len(order) or set(order) != set(sources)
            or len(order) != len(theories_map)
            or not all(NAME_RE.fullmatch(name) for name in order)
            or hashlib.sha256(build['root_content'].encode()).hexdigest() != build['root_sha256']):
        raise ValueError('Invalid repository seal or source manifest')

    source_hashes = {slot: digest(sources[slot]) for slot in order}
    timing_contaminated = sorted(slot for slot in order if _has_timing_markers(sources[slot]))
    clean_sources = not timing_contaminated

    embedded_tf = seal.get('theory_files')
    has_embedded_tf = isinstance(embedded_tf, dict) and bool(embedded_tf)
    theory_files = {}

    if has_embedded_tf:
        for slot, info in embedded_tf.items():
            if (slot not in source_hashes or not isinstance(info, dict)
                    or info.get('theory') not in theories_map
                    or info.get('seal_id') != theories_map[info['theory']]):
                raise ValueError(f'Invalid theory_files binding in repository seal for slot {slot!r}')
            recorded_hash = info.get('source_hash')
            if recorded_hash is not None and recorded_hash != source_hashes[slot]:
                raise ValueError(f'Mismatched source_hash in theory_files for slot {slot!r}')
            theory_files[slot] = {
                'theory': info['theory'],
                'seal_id': info['seal_id'],
                'source_hash': source_hashes[slot],
            }
    else:
        for t_name, sid in theories_map.items():
            pub_path = run / 'theories' / t_name / 'publication.json'
            if not pub_path.is_file():
                continue
            try:
                pub = json.loads(pub_path.read_text())
            except (OSError, ValueError):
                continue
            ckpt = pub.get('checkpoint_theory')
            pub_hash = (pub.get('seal_evidence') or {}).get('source_hash')
            if (ckpt in source_hashes and pub.get('seal_id') == sid
                    and pub_hash == source_hashes[ckpt] and ckpt not in theory_files):
                theory_files[ckpt] = {
                    'theory': t_name,
                    'seal_id': sid,
                    'source_hash': pub_hash,
                }

    theory_files_complete = (
        set(theory_files) == set(order)
        and {entry['theory'] for entry in theory_files.values()} == set(theories_map)
    )

    legacy_reasons = []
    if not clean_sources:
        legacy_reasons.append('timing_markers_present')
    if not has_embedded_tf:
        legacy_reasons.append('seal_missing_embedded_theory_files')
    if not theory_files_complete:
        legacy_reasons.append('incomplete_theory_files_mapping')

    is_legacy = bool(legacy_reasons)
    if is_legacy and not allow_legacy:
        raise ValueError(
            f"Legacy repository seal ({', '.join(legacy_reasons)}); "
            "pass allow_legacy=True or --allow-legacy to export unmodified legacy sources"
        )

    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)

    export_format = 'legacy-v1' if is_legacy else 'clean-v2'
    manifest = {
        'export_format': export_format,
        'clean_sources': clean_sources,
        'theory_files_complete': theory_files_complete,
        'repository_seal': checksum,
        'session': build['session'],
        'theories': order,
        'theory_files': theory_files,
        'ownership': seal.get('ownership', {}),
    }
    if legacy_reasons:
        manifest['legacy_reasons'] = legacy_reasons

    with TemporaryDirectory(dir=destination.parent) as staging:
        root = Path(staging) / 'repository'
        root.mkdir()
        (root / 'ROOT').write_bytes(build['root_content'].encode())
        for name in order:
            # Never alter sealed source bytes; hash binding to repository_seal is preserved verbatim.
            (root / (name + '.thy')).write_bytes(sources[name].encode())
        (root / 'export-manifest.json').write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + '\n',
            encoding='utf-8',
        )
        root.rename(destination)

    result = dict(
        export_format=export_format,
        clean_sources=clean_sources,
        theory_files_complete=theory_files_complete,
        repository_seal=checksum,
        theories=order,
        theory_files=theory_files,
        directory=str(destination),
    )
    if legacy_reasons:
        result['legacy_reasons'] = legacy_reasons
    return result
