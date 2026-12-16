"""Command-line entry point for a frozen Campaign and an isolated Worker command."""
import argparse
import fcntl
import json
from pathlib import Path
import signal
import subprocess

from regen.checker._runtime_io import digest, durable
from regen.checker.heap_integrity import manifest
from regen.checker.isabelle_node_checker import IsabelleChecker
from regen.management.budget import Budget
from regen.management.campaign import Campaign
from regen.preparation.checker_context import load_context


def checker_factory(ctx):
    def create(root, work, heaps, package):
        if package['required_base_import'] != ctx['base_import']:
            raise ValueError('Plan requires a different base environment')
        heaps.mkdir(parents=True, exist_ok=True)
        checker = IsabelleChecker(
            work, work, generated_dir=root / 'generated', heaps_dir=heaps,
            l4v_dir=ctx['l4v'], semantic_workspace=ctx['semantic_workspace'], isabelle_dir=ctx['isabelle'],
            **{k: ctx[k] for k in ('base_import', 'base_session', 'base_catalog', 'architecture', 'image')})
        checker.shared_heaps = ctx['heaps'].resolve()
        return checker
    return create


def recover(args):
    root = args.root
    with (root / 'campaign.lock').open('r') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        saved = json.loads((root / 'campaign.json').read_text())
        budget = Budget(root, saved['identity']['limits'])
        try:
            active = subprocess.check_output(['docker', 'ps', '--format', '{{.Names}}'], text=True)
            if any(prefix + args.operation_id in active.splitlines() for prefix in ('regen-agent-', 'regen-model-')):
                raise RuntimeError('Worker container still active')
            budget.close_tail(args.operation_id, json.loads(args.usage), args.note)
        finally:
            budget.close()


def main(argv=None, *, prog='python3 -m regen.management'):
    parser = argparse.ArgumentParser(prog=prog)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('run', 'resume'):
        p = sub.add_parser(action)
        p.add_argument('root', type=Path)
        p.add_argument('--upgrade-code', nargs=2, metavar=('OLD_SHA256','NEW_SHA256'))
        p.add_argument('--unknown-operation', action='append', default=[])
        p.add_argument('--until-generation-ms', type=int)
        p.add_argument('--bundle', type=Path, required=True)
        p.add_argument('--dataset', type=Path, required=True)
        p.add_argument('--workers', type=int, default=2)
        p.add_argument('--worker-close-grace', type=float, default=60, help='seconds for final model usage after handoff')
        p.add_argument('--worker-timeout', type=int, default=1800)
        p.add_argument('--slots', type=int, default=1)
        p.add_argument('--image', default='python:3.11-slim')
        p.add_argument('--log-mode', choices=('research','debug'), default='research')
        p.add_argument('--policy', choices=['facts_only', 'raw_workspace_browse', 'structured_library'],
                       default='structured_library')
        p.add_argument('--limits', type=json.loads, required=True, help=(
            'JSON budget and resource limits, including wall_seconds, tokens, disk_floor_gib, '
            'disk_floor_inodes and optional native_memory_units (candidate 1, cold audit 2, build 4)'))
        p.add_argument('--scheduling', choices=('demand', 'fifo'), default='demand',
                       help='Prioritize requested providers and ready consumers, or use the original FIFO ordering')
        mode = p.add_mutually_exclusive_group(required=True)
        mode.add_argument('--worker-command', type=json.loads)
        mode.add_argument('--model')
    p = sub.add_parser('recover-close-tail')
    p.add_argument('root', type=Path)
    p.add_argument('operation_id')
    p.add_argument('--usage', required=True)
    p.add_argument('--note', required=True)
    args = parser.parse_args(argv)
    if args.action == 'recover-close-tail':
        recover(args)
        return 0
    if args.unknown_operation and not args.upgrade_code:
        parser.error('Unknown operations require explicit upgrade approval')
    upgrade = (*args.upgrade_code, args.unknown_operation) if args.upgrade_code else None
    if args.worker_timeout <= 0:
        parser.error('Worker timeout must be positive')
    command = args.worker_command
    if args.model:
        from regen.infrastructure.audited_llm import model_settings
        from regen.management.model_worker import ModelWorker
        try:
            settings = model_settings()
        except FileNotFoundError:
            parser.error('Missing model settings. Set REGEN_MODEL_CONFIG to the prepared model configuration.')
        args.image = settings['model_isolation']['image']
        import hashlib
        if hashlib.sha256(Path(settings['codex_bin']).read_bytes()).hexdigest() != settings['codex_sha256']:
            parser.error('Pinned model executable changed')
        command = ModelWorker(args.model, settings)
        command_digest = digest([args.model, settings, command.effort])
    elif not isinstance(command, list) or not command or not all(isinstance(a, str) for a in command):
        parser.error('--worker-command must be a nonempty JSON array of strings')
    else:
        command_digest = digest(command)
    ctx = load_context(args.dataset)
    hashes = manifest(ctx['heaps'])
    if any(p.name.startswith(('Generated_', 'Sealed_')) for p in ctx['heaps'].rglob('*')):
        raise ValueError('Base includes generated sessions')
    images = subprocess.check_output(['docker', 'image', 'inspect', '--format', '{{.Id}}',
                                      ctx['image'], args.image], text=True).splitlines()
    identity = dict(context=ctx['checker_context_id'], heaps=digest(hashes), images=images,
                    command=command_digest, model=args.model, worker_timeout=args.worker_timeout)
    with Campaign(args.root, args.bundle, checker_factory(ctx), resume=args.action == 'resume',
                  workers=args.workers, slots=args.slots, log_mode=args.log_mode, limits=args.limits, policy=args.policy,
                  upgrade=upgrade, until_ms=args.until_generation_ms, scheduling=args.scheduling,
                  worker_close_grace=args.worker_close_grace, foundation=ctx['premise_database_path'], environment=identity) as campaign:
        signal.signal(signal.SIGTERM, lambda *_: campaign.pause())
        signal.signal(signal.SIGINT, lambda *_: campaign.pause())
        result = campaign.run(command, image=args.image, timeout=args.worker_timeout)
        durable(args.root / 'report.json', result)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if 'repository_seal' in result else 2


if __name__ == '__main__':
    raise SystemExit(main())
