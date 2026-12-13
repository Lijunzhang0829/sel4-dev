"""Standard short-context API estimates, not a provider invoice.

https://developers.openai.com/api/docs/pricing/ (2026-12-12).
One unit is a tenth of a microdollar. No explicit prompt-cache writes.
"""
from regen.management.budget import validate_usage


def sol_estimate(usage):
    u = validate_usage(usage)
    cached = u['cached_input_tokens']
    charged = {'uncached_input': u['input_tokens'] - cached,
               'cached_input': cached, 'output': u['output_tokens']}
    rates = {'uncached_input': 20, 'cached_input': 1, 'output': 100}
    parts = {k: n * rates[k] for k, n in charged.items()}
    return dict(model='gpt-6.2-sol', tariff='standard-short-20261212',
                tokens=charged, usd_per_million={k: n / 10 for k, n in rates.items()},
                estimated_usd=sum(parts.values()) / 10_000_000)


def planner_receipts(output, model):
    import json
    receipts = []
    for path in sorted((output / 'transcript').glob('*.ndjson')):
        for line in path.read_text().splitlines():
            event = json.loads(line)
            if event.get('type') == 'turn.completed':
                receipts.append(validate_usage(event['usage']))
    result = dict(model=model, completed_turns=len(receipts))
    if receipts:
        result['usage'] = {k: sum(item[k] for item in receipts) for k in receipts[0]}
        if model == 'gpt-6.2-sol':
            result['price'] = sol_estimate(result['usage'])
    return result
