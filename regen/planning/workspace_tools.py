"""Stdlib-only client (/tool.py) for the trusted Initial Planning service.

Reads /workspace/plan.json live once on draft-dependent commands (`status`,
`catalog --unassigned`, `validate`, `preflight`, `submit`) and fails closed on
parse errors so stale server state is never returned. Ordinary `catalog` queries
never attach the draft.
"""
import argparse
import json
import os
from pathlib import Path
import socket
import stat
import sys

MAX_PLAN_BYTES = 4_000_000
MAX_NOTES_BYTES = 512_000


def _read_regular_nofollow(path: Path, max_bytes: int) -> str:
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'{path} must be a regular file')
        if info.st_size > max_bytes:
            raise ValueError(f'{path} exceeds size limit ({max_bytes} bytes)')
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f'{path} exceeds size limit ({max_bytes} bytes)')
    return raw.decode('utf-8')


def _read_live_draft(plan_path: str, *, include_notes: bool = False):
    p = Path(plan_path)
    text = _read_regular_nofollow(p, MAX_PLAN_BYTES)
    proposal = json.loads(text)
    notes = None
    if include_notes:
        notes_path = p.parent / 'NOTES.md'
        if notes_path.exists():
            try:
                notes = _read_regular_nofollow(notes_path, MAX_NOTES_BYTES)
            except (OSError, UnicodeError, ValueError):
                notes = None
    return proposal, notes


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        'action',
        choices=[
            'catalog', 'context', 'contracts', 'definitions',
            'search', 'inspect', 'status', 'validate', 'preflight', 'submit',
        ],
    )
    parser.add_argument('values', nargs='*')
    parser.add_argument('--limit', type=int, default=24)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--context', dest='context_id', default=None,
                        help='filter catalog by context_id (e.g. CTX_01)')
    parser.add_argument('--identifier', default=None,
                        help='filter catalog by navigation identifier substring')
    parser.add_argument('--unassigned', action='store_true',
                        help='filter catalog to unassigned Specs in live plan.json')
    parser.add_argument('--plan', default='plan.json',
                        help='draft plan JSON path for --unassigned (default: plan.json)')
    parser.add_argument('--socket', default=os.environ.get('REGEN_PLANNER_SOCK', '/api/planner.sock'))
    args = parser.parse_args(argv)

    request = {
        'action': args.action,
        'values': args.values,
        'limit': args.limit,
        'offset': args.offset,
    }
    if args.context_id is not None:
        request['context_id'] = args.context_id
    if args.identifier is not None:
        request['identifier'] = args.identifier
    if args.unassigned:
        if args.action != 'catalog':
            parser.error('--unassigned is supported only with action=catalog')
        request['unassigned'] = True

    try:
        if args.action == 'catalog' and args.unassigned:
            proposal, _ = _read_live_draft(args.plan, include_notes=False)
            request['proposal'] = proposal
        elif args.action in {'status', 'validate', 'preflight', 'submit'}:
            if len(args.values) > 1:
                parser.error('provide at most one plan JSON file path')
            plan_file = args.values[0] if args.values else args.plan
            include_notes = args.action in {'status', 'validate'}
            proposal, notes = _read_live_draft(plan_file, include_notes=include_notes)
            request['proposal'] = proposal
            if notes is not None:
                request['notes_text'] = notes
    except (OSError, UnicodeError, ValueError) as exc:
        print(json.dumps({
            'valid': False,
            'error': f'Failed to read live draft JSON: {type(exc).__name__}: {exc}',
        }, ensure_ascii=False, indent=2))
        return 1

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.connect(args.socket)
        client.sendall(json.dumps(request, ensure_ascii=False).encode('utf-8') + b'\n')
        client.shutdown(socket.SHUT_WR)
        with client.makefile('rb') as stream:
            response = json.loads(stream.readline(8_000_001))
    print(json.dumps(response, ensure_ascii=False, indent=2))
    return 1 if response.get('valid') is False or response.get('error') else 0


if __name__ == '__main__':
    sys.exit(main())
