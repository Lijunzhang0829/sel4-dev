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
    transcript_dir = output / 'transcript'
    meta_paths = sorted(transcript_dir.glob('*.meta.json')) if transcript_dir.is_dir() else []
    ndjson_paths = sorted(transcript_dir.glob('*.ndjson')) if transcript_dir.is_dir() else []
    receipts = []
    files_with_receipts = 0
    for path in ndjson_paths:
        file_receipts = []
        for line in path.read_text().splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get('type') == 'turn.completed':
                file_receipts.append(validate_usage(event['usage']))
        if file_receipts:
            files_with_receipts += 1
            receipts.extend(file_receipts)
    if meta_paths:
        complete = (files_with_receipts == len(meta_paths)) and bool(receipts)
    else:
        complete = bool(receipts) and (files_with_receipts == len(ndjson_paths))
    result = dict(
        model=model,
        launched_calls=len(meta_paths) or len(ndjson_paths),
        completed_turns=len(receipts),
        receipts_complete=complete,
    )
    if receipts:
        result['usage'] = {k: sum(item[k] for item in receipts) for k in receipts[0]}
        if model == 'gpt-6.2-sol':
            price = sol_estimate(result['usage'])
            price['receipts_complete'] = complete
            result['price'] = price
    elif model == 'gpt-6.2-sol':
        price = sol_estimate({})
        price['receipts_complete'] = False
        result['price'] = price
    return result
