"""Summarize one plan and campaign without printing prompts or raw provider output."""
import argparse
import json
from pathlib import Path


def summary(plan, run):
    planning = json.loads((plan / 'plan-summary.json').read_text())
    identity = json.loads((run / 'campaign.json').read_text())['identity']
    if (identity['plan'] != planning['plan_id']
            or identity['environment']['context'] != planning['checker_context_id']):
        raise ValueError('The plan and Campaign use different inputs')
    result = json.loads((run / 'report.json').read_text())
    metrics = result.get('metrics', {})
    steps = {}
    if (plan / 'workspace-binding.json').exists():
        steps['planning'] = planning.get('planning', {}).get('price')
    if identity['environment'].get('model'):
        steps['construction'] = metrics.get('model_price_estimate')
    missing = [key for key, value in steps.items() if not value or not value.get('receipts_complete', True)]
    return {
        'plan_id': identity['plan'], 'repository_seal': result.get('repository_seal'),
        'status': 'verified' if result.get('repository_seal') else result.get('status'),
        'fixed_specs': planning['fixed_specs'], 'completed': metrics.get('fixed_specs_completed'),
        'proof_loc': metrics.get('total_proof_loc'), 'estimates': steps,
        'unconfirmed_stages': missing,
        'estimated_usd': None if missing else round(sum(part['estimated_usd'] for part in steps.values()), 7),
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path)
    parser.add_argument('run', type=Path)
    args = parser.parse_args()
    print(json.dumps(summary(args.plan, args.run), indent=2))
