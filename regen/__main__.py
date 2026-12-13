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
    selected = [c for c in source['contracts'] if c['name'] in names]
    if (len(set(names)) != len(names) or len(selected) != len(names)
            or {c['name'] for c in selected} != set(names)):
        raise ValueError('Each selected Spec name must identify exactly one contract')
    result = {k: source[k] for k in ('schema_version', 'artifact_type', 'benchmark',
              'context_profiles', 'parent_premises', 'planner_interfaces') if k in source}
    result['contracts'] = selected
    result['planning_input_id'] = 'subset:' + sha256_json([source['planning_input_id'], selected])
    return result


def plan(dataset, output, names, proposal=None, model=None):
    dataset = dataset.resolve()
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
        policy = {'model': {'model': model, 'timeout_seconds': 240}, 'max_calls': 1,
                  'max_timeout_continuations': 0, '_allow_external_call': True}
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
    summary = dict(plan_id=plan_id, checker_context_id=ctx['checker_context_id'],
                   theories=list(packages), fixed_specs=len(specs), selected_names=names)
    if model:
        from regen.management.pricing import planner_receipts
        summary['planning'] = planner_receipts(output, model)
    save(output / 'plan-summary.json', summary)
    return summary


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ('run', 'resume', 'recover-close-tail'):
        return manage(argv)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('run', 'resume', 'recover-close-tail'):
        sub.add_parser(action)
    export = sub.add_parser('export', help='extract the sealed ROOT and Theory files')
    export.add_argument('run', type=Path)
    export.add_argument('destination', type=Path)
    p = sub.add_parser('plan')
    p.add_argument('output', type=Path)
    p.add_argument('--dataset', required=True, type=Path)
    p.add_argument('--spec', action='append', default=[], help='exact unique Spec name, repeatable')
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--proposal', type=Path, help='owner-blind plan JSON')
    mode.add_argument('--single-theory', action='store_true')
    mode.add_argument('--model', help='explicitly run the external planning agent')
    args = parser.parse_args(argv)
    if args.action == 'export':
        from regen.management.export import export_repository
        print(json.dumps(export_repository(args.run, args.destination)))
        return 0
    proposal = json.loads(args.proposal.read_text()) if args.proposal else None
    print(json.dumps(plan(args.dataset, args.output, args.spec, proposal, args.model)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
