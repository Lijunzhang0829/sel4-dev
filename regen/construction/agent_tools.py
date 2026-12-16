"""Stdlib-only client (/tool.py) for the Theory Subagent three-port service.

Exposes Construction, Proof Library, and Management narrow-port operations over
a local UNIX domain socket without requiring third-party packages inside the
agent sandbox. Theory identity and `lease_epoch` are bound server-side.
"""
import argparse
import json
import os
from pathlib import Path
import socket
import sys

ACTIONS = (
    # Port 1: Construction
    'summary',
    'read_entry',
    'edit_proof',
    'edit_proofs',
    'add_helper',
    'check_sketch',
    'check_probe',
    'submit_check',
    'wait_check',
    # Port 2: Proof Library
    'lib_query',
    'lib_expand',
    'lib_new_since',
    'propose_generalization',
    # Port 3: Management
    'request_import',
    'import_status',
    'propose_migrate_spec',
    'yield_theory',
    'request_seal',
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=ACTIONS)
    parser.add_argument('--payload', default=None, help='inline JSON object payload')
    parser.add_argument('--payload-file', default=None, help='path to JSON object payload file')
    parser.add_argument('--entry-id', default=None)
    parser.add_argument('--artifact-id', default=None)
    parser.add_argument('--task-id', default=None)
    parser.add_argument('--base-sha256', default=None)
    parser.add_argument('--proof-body', default=None)
    parser.add_argument('--adapted-from', nargs='*', default=None)
    parser.add_argument('--purpose', default=None)
    parser.add_argument('--page', type=int, default=None)
    parser.add_argument('--page-size', type=int, default=None)
    parser.add_argument('--ack', action='store_true')
    parser.add_argument(
        '--socket',
        default=os.environ.get('REGEN_THEORY_SOCK', '/api/theory.sock'),
    )
    args = parser.parse_args(argv)

    body = {}
    try:
        if args.payload_file:
            body.update(json.loads(Path(args.payload_file).read_text(encoding='utf-8')))
        if args.payload:
            body.update(json.loads(args.payload))
    except (OSError, UnicodeError, ValueError) as exc:
        print(json.dumps({
            'ok': False,
            'error_type': type(exc).__name__,
            'error': f'Failed to parse request payload: {exc}',
        }, ensure_ascii=False, indent=2))
        return 1

    if args.entry_id is not None:
        body.setdefault('entry_id', args.entry_id)
    if args.artifact_id is not None:
        body.setdefault('artifact_id', args.artifact_id)
    if args.task_id is not None:
        body.setdefault('task_id', args.task_id)
    if args.base_sha256 is not None:
        body.setdefault('base_sha256', args.base_sha256)
    if args.proof_body is not None:
        body.setdefault('proof_body', args.proof_body)
    if args.adapted_from is not None:
        body.setdefault('adapted_from', args.adapted_from)
    if args.purpose is not None:
        body.setdefault('purpose', args.purpose)
    if args.page is not None:
        body.setdefault('page', args.page)
    if args.page_size is not None:
        body.setdefault('page_size', args.page_size)
    if args.ack:
        body['ack'] = True

    request = {'action': args.action, 'params': body}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(300.0)
            client.connect(args.socket)
            client.sendall(json.dumps(request, ensure_ascii=False).encode('utf-8') + b'\n')
            client.shutdown(socket.SHUT_WR)
            with client.makefile('rb') as stream:
                raw = stream.readline(4_000_001)
                if not raw:
                    raise RuntimeError('Empty response from TheoryAgentHarness socket')
                response = json.loads(raw)
    except Exception as exc:
        print(json.dumps({
            'ok': False,
            'error_type': type(exc).__name__,
            'error': str(exc),
        }, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(response, ensure_ascii=False, indent=2))
    return 0 if response.get('ok', False) else 1


if __name__ == '__main__':
    sys.exit(main())
