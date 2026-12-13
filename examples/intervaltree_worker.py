"""Offline RPC smoke test for the three overlap declarations. No model calls."""
import json
import subprocess


def rpc(action, **params):
    response = subprocess.check_output(['python', '/tool.py', action, '--payload', json.dumps(params)])
    return json.loads(response)['data']


def main():
    ids = rpc('summary')['open_ids']
    for key in ids:
        rpc('edit_proof', entry_id=key, base_sha256=rpc('summary')['source_sha256'],
            proof_body='by (auto simp: overlaps_def)')
    check = rpc('submit_check', entry_ids=ids)
    result = rpc('wait_check', task_id=check['task_id'])
    if set(result['new_green']) != set(ids):
        raise RuntimeError(result)
    rpc('request_seal', source_sha256=rpc('summary')['source_sha256'])


try:
    main()
finally:
    print(json.dumps(dict(type='turn.completed', usage=dict(input_tokens=0, output_tokens=0))))
