"""Write-ahead decisions. Only committed images are replayed, in decision order."""
from copy import deepcopy
import json
import os
import threading
from pathlib import Path
from uuid import uuid4

from regen.checker._runtime_io import digest, durable
from regen.construction.document import DocumentStore
from regen.construction.workspace import _validate_journal_transition
from regen.execution.proof_commits import ProofCommits


class Journal:
    def __init__(self, root, campaign_id):
        self.root = Path(root)
        self.campaign_id = campaign_id
        self.directory = self.root / 'management'
        self.lock = threading.RLock()
        self.events = []
        self.pending = set()
        self.head = None
        self.fault = lambda phase: None
        for path in sorted(self.directory.glob('*.json')):
            event = json.loads(path.read_text())
            checksum = event.pop('event_sha256')
            if (checksum != digest(event) or event['parent'] != self.head
                    or event['campaign'] != campaign_id or event['seq'] != len(self.events) + 1):
                raise ValueError('Damaged Management journal')
            self.head = checksum
            self.events.append(event)
        done = {e['tx_id'] for e in self.events if e['kind'] == 'applied'}
        for event in list(self.events):
            if event['kind'] == 'decision' and event['tx_id'] not in done:
                self.apply(event, {})

    def add(self, kind, **fields):
        with self.lock:
            if {'event_sha256', 'campaign', 'seq', 'parent', 'kind'} & fields.keys():
                raise ValueError('Reserved journal metadata field')
            number = len(self.events) + 1
            if getattr(self, 'stamp', None):
                fields.update(zip(('segment_id','wall_unix_ms','charged_elapsed_ms'), self.stamp()))
            event = dict(campaign=self.campaign_id, seq=number, parent=self.head, kind=kind, **fields)
            checksum = digest(event)
            durable(self.directory / f'{number:09d}.json', dict(event, event_sha256=checksum), immutable=True)
            self.events.append(event)
            self.head = checksum
            return event

    def commit(self, images, workspaces):
        with self.lock:
            self.fault('pre-commit')
            decision = self.add('decision', tx_id=uuid4().hex, images=images)
            self.pending.add(decision['tx_id'])
            try:
                self.fault('post-decision')
                self.apply(decision, workspaces)
            except BaseException:
                # A durable decision must be replayed before another lease can write.
                for image in images:
                    ws = workspaces.get(image['package']['theory'])
                    if ws is not None:
                        ws._recovery_required = True
                raise

    def apply(self, decision, workspaces):
        for i, image in enumerate(decision['images']):
            package = image['package']
            name = package['theory']
            root = self.root / 'theories' / name
            ws = workspaces.get(name)
            if image['event'] == 'import_revision':
                from regen.management.imports import validate_context
                revision = image['state']['context_revision']
                root_dir = root / 'contexts'
                staged = root_dir / image['staged_context']
                target = root_dir / str(revision)
                if staged.exists():
                    if target.exists():
                        raise ValueError('Conflicting import context')
                    validate_context(staged, image['state'])
                    staged.rename(target)
                    fd = os.open(root_dir, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                validate_context(target, image['state'])
                if ws:
                    ws.checker.close_prefix()
            journal = ws.journal if ws else ProofCommits(
                root / 'acceptance', {'run_id': self.campaign_id, 'theory': name},
                _validate_journal_transition(lambda: package))
            journal.replay()
            head = journal._verified['commit_id']
            if head == image['parent']:
                journal.append(image['event'], image['state'], dict(image['evidence'], tx_id=decision['tx_id']))
            elif journal.replay() != image['state']:
                raise ValueError('Cannot replay transaction on divergent workspace')
            durable(root / 'spec_manifest.json', package)
            store = DocumentStore(root / 'document', package, image['state'], image['state']['context_imports'])
            store._write(image['draft'], {'origin': decision['tx_id']})
            durable(root / 'construction_state.json', image['meta'])
            if ws:
                ws.meta = deepcopy(image['meta'])
                ws.package = deepcopy(package)
            if i == 0 and len(decision['images']) > 1:
                self.fault('source-written')
        self.add('applied', tx_id=decision['tx_id'])
        self.pending.discard(decision['tx_id'])
