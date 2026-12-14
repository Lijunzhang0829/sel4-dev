"""Standard short-context API estimates, not a provider invoice.

https://developers.openai.com/api/docs/pricing/ (2026-12-12).
One unit is a tenth of a microdollar. No explicit prompt-cache writes.
"""
import hashlib
import io
import json

from regen.management.budget import USAGE_FIELDS, validate_usage
from regen.management.workers import UsageStream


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


def _empty_usage():
    return {k: 0 for k in USAGE_FIELDS}


def _add_usage(dst, src):
    return {k: dst.get(k, 0) + src.get(k, 0) for k in USAGE_FIELDS}


def _call_prefix(path, suffix):
    name = path.name
    return name[:-len(suffix)] if name.endswith(suffix) else path.stem


def planner_receipts(output, model):
    transcript_dir = output / 'transcript'
    meta_paths = sorted(transcript_dir.glob('*.meta.json')) if transcript_dir.is_dir() else []
    ndjson_paths = sorted(transcript_dir.glob('*.ndjson')) if transcript_dir.is_dir() else []

    meta_by_id = {_call_prefix(p, '.meta.json'): p for p in meta_paths}
    ndjson_by_id = {_call_prefix(p, '.ndjson'): p for p in ndjson_paths}
    call_ids = sorted(set(meta_by_id) | set(ndjson_by_id))

    observed_usage = _empty_usage()
    confirmed_usage = _empty_usage()
    completed_turns = 0
    incomplete_reasons = []

    if not call_ids:
        incomplete_reasons.append('no_transcripts')

    for cid in call_ids:
        call_ok = True
        expected_sha = None
        meta_path = meta_by_id.get(cid)
        ndjson_path = ndjson_by_id.get(cid)

        if meta_path is None:
            call_ok = False
            incomplete_reasons.append(f'{cid}: missing_meta')
        elif meta_path is not None:
            try:
                meta = json.loads(meta_path.read_text(encoding='utf-8'))
                if not isinstance(meta, dict):
                    raise ValueError('meta must be an object')
            except (OSError, ValueError):
                meta = {}
                call_ok = False
                incomplete_reasons.append(f'{cid}: invalid_meta_json')
            else:
                if meta.get('timed_out') is not False:
                    call_ok = False
                    incomplete_reasons.append(f'{cid}: timed_out')
                rc = meta.get('returncode')
                if type(rc) is not int or rc != 0:
                    call_ok = False
                    incomplete_reasons.append(f'{cid}: returncode={rc}')
                st = meta.get('state')
                if st != 'complete':
                    call_ok = False
                    incomplete_reasons.append(f'{cid}: state={st}')
                expected_sha = meta.get('raw_sha256')
                if not expected_sha:
                    call_ok = False
                    incomplete_reasons.append(f'{cid}: missing_raw_sha256')

        if ndjson_path is None or not ndjson_path.is_file():
            call_ok = False
            incomplete_reasons.append(f'{cid}: missing_ndjson')
            continue

        raw_bytes = ndjson_path.read_bytes()
        if expected_sha and hashlib.sha256(raw_bytes).hexdigest() != expected_sha:
            call_ok = False
            incomplete_reasons.append(f'{cid}: raw_sha256_mismatch')
        stream = UsageStream(strict_json=True)
        stream.drain(io.BytesIO(raw_bytes), eof=True)

        completed_turns += stream.completed_turns
        if stream.usage:
            observed_usage = _add_usage(observed_usage, validate_usage(stream.usage))

        if stream.invalid_json_lines > 0:
            call_ok = False
            incomplete_reasons.append(f'{cid}: invalid_or_torn_json')
        if stream.open_turn:
            call_ok = False
            incomplete_reasons.append(f'{cid}: open_turn')
        if stream.uncertain:
            call_ok = False
            incomplete_reasons.append(f'{cid}: uncertain_usage_stream')
        if stream.completed_turns == 0 and stream.zero_cost_failure_kind is None:
            call_ok = False
            incomplete_reasons.append(f'{cid}: missing_turn_receipt')

        if call_ok and stream.usage:
            confirmed_usage = _add_usage(confirmed_usage, validate_usage(stream.usage))

    complete = bool(call_ids) and not incomplete_reasons and completed_turns > 0
    result = dict(
        model=model,
        launched_calls=len(call_ids),
        completed_turns=completed_turns,
        receipts_complete=complete,
        observed_usage=observed_usage,
        confirmed_usage=confirmed_usage,
    )
    if incomplete_reasons:
        result['incomplete_reasons'] = incomplete_reasons
    if completed_turns > 0:
        result['usage'] = dict(observed_usage)
        if model == 'gpt-6.2-sol':
            price = sol_estimate(observed_usage)
            price['receipts_complete'] = complete
            price['confirmed_usd'] = sol_estimate(confirmed_usage)['estimated_usd']
            result['price'] = price
    elif model == 'gpt-6.2-sol':
        price = sol_estimate({})
        price['receipts_complete'] = False
        price['confirmed_usd'] = 0.0
        result['price'] = price
    return result
