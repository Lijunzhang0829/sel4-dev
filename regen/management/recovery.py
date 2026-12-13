"""Frozen run identity and planning input verification."""
import hashlib
import subprocess
import json
from pathlib import Path

from regen.checker._runtime_io import digest
from regen.planning.schema import NAME_RE, sha256_json


def code_fingerprint(root=Path(__file__).resolve().parents[1]):
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
    files = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted(root.rglob('*')) if p.is_file() and p.suffix in {'.py', '.ML', '.thy', '.sh'}}
    return {'git_head': head, 'source_sha256': digest(files), 'files': files}


def read_bundle(folder):
    folder = Path(folder)
    plan = json.loads((folder / 'repository-plan.json').read_text())
    files = json.loads((folder / 'file-generation-list.json').read_text())
    core = {k: v for k, v in plan.items() if k != 'plan_id'}
    if plan['plan_id'] != 'initial-plan:' + sha256_json(core)[:20] or files['plan_id'] != plan['plan_id']:
        raise ValueError('Initial plan identity mismatch')
    specs, packages = {}, {}
    for i, (entry, file) in enumerate(zip(plan['theories'], files['files'], strict=True), 1):
        name = entry['theory']
        slot = f'Generated_{i:02d}'
        if (not NAME_RE.fullmatch(name) or name.lower() in {t.lower() for t in packages}
                or file['projection'] != f'projections/{slot}.json' or file['order'] != i
                or entry['file_slot'] != slot + '.thy' or file['file_slot'] != entry['file_slot']
                or file['theory'] != name or not entry['contracts']):
            raise ValueError('Invalid Theory projection')
        pkg = json.loads((folder / file['projection']).read_text())
        expected = {**entry, **{k: plan[k] for k in ('plan_id', 'planning_input_id', 'schema_version')}}
        ids = [c['contract_id'] for c in pkg['contracts']]
        if (pkg != expected or sha256_json(pkg) != file['projection_sha256']
                or ids != entry['contract_ids'] or ids != file['contract_ids']
                or pkg['required_base_import'] != plan['required_base_import']):
            raise ValueError('Projection binding mismatch')
        for contract in pkg['contracts']:
            key = contract['contract_id']
            if key in specs:
                raise ValueError('Duplicate fixed Spec')
            specs[key] = contract
        packages[name] = pkg
    if not specs:
        raise ValueError('Empty Campaign')
    return plan['plan_id'], packages, specs
