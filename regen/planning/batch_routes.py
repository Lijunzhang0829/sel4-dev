"""Observational batch node result extraction; no partial GREEN inference."""
import re


def node_results(old, candidate, evidence):
    check = evidence['check']
    new = [k for k in candidate['accepted_order'] if k not in old['proofs']]
    log = check.get('log_content', '')
    started = re.findall(r'^REGEN_NODE (.+)$', log, re.M)
    ended = set(re.findall(r'^REGEN_TIMING_END (\S+) ', log, re.M))
    failed = next((k for k in reversed(started) if k in new and k not in ended), None)
    result = []
    graph_failed = evidence.get('graph_check') is not None and evidence['graph_check'].get('verdict') != 'green'
    for key in new:
        status = (
            'not_checked' if check.get('failure_scope') == 'native_preparation' else
            'undetermined' if check.get('verdict') == 'undetermined' else
            'audited_green' if check.get('verdict') == 'green' else
            'declaration_rejected' if graph_failed else
            'completed_uncommitted' if key in ended else
            'failed' if key == failed else
            'not_reached' if failed and key not in started else 'unknown'
        )
        result.append({
            'node_id': key,
            'status': status,
            'accepted': False,
            'notice': 'Only an entirely GREEN batch may be committed. Completed commands are not independent proof audit.',
        })
    return result
