"""ProofMason entry point for prepared datasets and frozen campaigns."""
import argparse
import json
from pathlib import Path
import sys

from regen.management.__main__ import main as manage
from regen.management.recovery import read_bundle
from regen.planning.schema import SCHEMA_VERSION, sha256_json
from regen.planning.workspace_harness import WorkspaceHarness, save
from regen.planning.workspace_planner import run_agent
from regen.planning.workspace_preflight import native_checker
from regen.preparation.checker_context import load_context


def select_specs(source, names):
    if not names:
        return source
    if len(set(names)) != len(names):
        raise ValueError('Duplicate Spec selectors are not allowed')
    contracts = source['contracts']
    matched_ids = set()
    for selector in names:
        by_id = [c for c in contracts if c['contract_id'] == selector]
        if len(by_id) == 1:
            matched_ids.add(by_id[0]['contract_id'])
            continue
        if len(by_id) > 1:
            raise ValueError(f'Ambiguous contract_id selector: {selector}')
        by_name = [c for c in contracts if c['name'] == selector]
        if len(by_name) != 1:
            raise ValueError(
                f'Each selected Spec must identify exactly one contract (got {len(by_name)} for {selector!r}; '
                'pass unique contract_id when short names collide across locales)'
            )
        matched_ids.add(by_name[0]['contract_id'])
    if len(matched_ids) != len(names):
        raise ValueError('Selectors resolved to overlapping contracts')
    selected = [c for c in contracts if c['contract_id'] in matched_ids]
    result = {k: source[k] for k in ('schema_version', 'artifact_type', 'benchmark',
              'context_profiles', 'parent_premises', 'planner_interfaces') if k in source}
    result['contracts'] = selected
    result['planning_input_id'] = 'subset:' + sha256_json([source['planning_input_id'], selected])
    return result


def plan(dataset, output, names, proposal=None, model=None, *,
         timeout_seconds=600, max_continuations=2):
    if timeout_seconds <= 0 or max_continuations < 0:
        raise ValueError('timeout_seconds must be > 0 and max_continuations >= 0')
    dataset = Path(dataset).resolve()
    output = Path(output).resolve()
    import time
    started = time.monotonic()
    ctx = load_context(dataset)
    original = dataset / 'repository-planning-input.json'
    source = select_specs(json.loads(original.read_text()), names)
    if source['parent_premises']['database_sha256'] != ctx['premise_database_sha256']:
        raise ValueError('Planning and checker premise databases differ')
    output.mkdir(parents=True, exist_ok=False)
    scoped = output / 'scope.json'
    (output / 'parent-premises.sqlite').symlink_to(ctx['premise_database_path'])
    source['parent_premises']['database'] = 'parent-premises.sqlite'
    save(scoped, source)
    if model:
        policy = {'model': {'model': model, 'timeout_seconds': int(timeout_seconds)},
                  'max_calls': 1 + int(max_continuations),
                  'max_timeout_continuations': int(max_continuations),
                  '_allow_external_call': True}
        run_agent(scoped, policy, output, dataset_root=dataset)
    else:
        harness = WorkspaceHarness(scoped, output, native_checker(dataset))
        if proposal is None:
            proposal = dict(schema_version=SCHEMA_VERSION, theories=[dict(
                name='Selected_Specs', rationale='Shared prepared semantic environment',
                contract_ids=[c['contract_id'] for c in harness.view.payload['contracts']])])
        result = harness.dispatch(dict(action='submit', proposal=proposal))
        if not result.get('submitted'):
            raise ValueError(result)
        harness.artifacts()
    plan_id, packages, specs = read_bundle(output / 'bundle')
    summary = dict(planning_seconds=time.monotonic() - started, plan_id=plan_id, checker_context_id=ctx['checker_context_id'],
                   theories=list(packages), fixed_specs=len(specs), selected_names=names)
    if model:
        from regen.management.pricing import planner_receipts
        summary['planning'] = planner_receipts(output, model)
    save(output / 'plan-summary.json', summary)
    return summary


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ('status', 'audit-cutoff', 'analyze'):
        from regen.management.reporting import main as report
        return report(argv)
    if argv and argv[0] in ('run', 'resume', 'recover-close-tail'):
        return manage(argv, prog='python3 -m regen')
    parser = argparse.ArgumentParser(prog='python3 -m regen', description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    p = sub.add_parser('plan', help='run Initial Planning and native declaration preflight on a prepared dataset')
    p.add_argument('output', type=Path)
    p.add_argument('--dataset', required=True, type=Path)
    p.add_argument('--spec', action='append', default=[],
                   help='unique Spec short name or unique contract_id, repeatable')
    p.add_argument('--plan-timeout', type=int, default=600,
                   help='per-call timeout in seconds when --model is used (default: 600)')
    p.add_argument('--max-continuations', type=int, default=2,
                   help='maximum checkpoint timeout continuations when --model is used (default: 2)')
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--proposal', type=Path, help='owner-blind plan JSON')
    mode.add_argument('--single-theory', action='store_true')
    mode.add_argument('--model', help='explicitly run the external planning agent')
    sub.add_parser('run', help='execute parallel Theory Construction, Proof Library, and final cleanroom verification')
    sub.add_parser('resume', help='resume an interrupted Campaign under identical frozen code and input identity')
    sub.add_parser('recover-close-tail', help='manually close an unconfirmed Worker usage tail after auditing receipts')
    export = sub.add_parser('export', help='extract the sealed ROOT, clean Theory files, and export-manifest.json')
    export.add_argument('run', type=Path)
    export.add_argument('destination', type=Path)
    export.add_argument('--allow-legacy', action='store_true',
                        help='export unmodified legacy v1 seals while marking legacy-v1 in export-manifest.json')
    args = parser.parse_args(argv)
    if args.action == 'export':
        from regen.management.export import export_repository
        print(json.dumps(export_repository(args.run, args.destination, allow_legacy=args.allow_legacy)))
        return 0
    proposal = json.loads(args.proposal.read_text()) if args.proposal else None
    print(json.dumps(plan(
        args.dataset, args.output, args.spec, proposal, args.model,
        timeout_seconds=args.plan_timeout, max_continuations=args.max_continuations,
    )))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
