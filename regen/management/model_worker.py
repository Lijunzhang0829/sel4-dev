"""Optional Codex adapter. Execution requires an explicit model selection."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from regen.infrastructure.model_isolation import ModelIsolation
from regen.infrastructure.private_auth_home import clean_codex_home
from regen.infrastructure.provider_runtime import (
    prepare_provider_home, provider_isolation_options, provider_requires_auth,
)
from regen.planning.planner_owner_guard import owner_identity
from regen.planning.workspace_planner import container_command


INSTRUCTION = """Construct the Isabelle Theory in /input/summary.json. Use python3 /tool.py ACTION --payload JSON.
Start from /input/summary.json (no initial summary call needed); use read_entry with entry_id for exact goals.
Use lib_query with entry_id and lib_expand with artifact_id to reuse helper proofs. Cite only direct facts.
For certified imports first collect pending checks, then request_import with background=true,
provider_theory, seal_id, expected_context_revision and a unique request_id. Reuse the ID if the
reply was lost. If importing, finish immediately. Management will reassign this theory after rechecking.
Read last_import on the next dispatch. import_status accepts a previous request_id.
If waiting_consumers lists other theories, they need this provider's certified exports.
Use prior_waiting to look up dependencies again. Confirm visibility with lib_query before citing a fact.
To edit multiple goals at once, prefer edit_proofs with edits=[{entry_id, proof_body}, ...] and base_sha256.
edit_proof, edit_proofs and add_helper return the updated source_sha256 directly—chain that source_sha256
instead of calling summary between edits. For add_helper supply helper_id, statement, intended_consumers
(local spec ids), proof_body and base_sha256. Prefer helpers with multiple real uses.
Use submit_check with entry_ids and source_sha256, then work on independent open proofs or retrieval
while checks run. Do not edit protected entries or change structure until checks finish.
Use wait_check with task_id to collect results. still_running means the task remains live, do not resubmit.
If yielding returns draining, exit immediately. Retry not_checked entries separately after a watchdog.
For a hard or repeatedly failing draft, check_probe with target_entry_id, source_sha256 and optional
timeout_seconds (1–30) gives disposable diagnostics. Only submit_check can accept the proof.
If repeated probes leave the same goals, seek a helper or record the dependency when yielding.
Do not use sorry or change fixed statements. Continue through open goals while progressing. If stuck, yield_theory
with a summary and obstacles array. If waiting for a provider, include waiting_for_theories or
waiting_for_artifacts as arrays of IDs and wait_mode (all or any). When all fixed goals are accepted, request_seal with latest source_sha256.
After yield or seal, finish immediately. /workspace is only for notes. The host owns all proof state.
"""


@dataclass(frozen=True)
class ModelWorker:
    model: str
    settings: dict
    effort: str = 'medium'

    @contextmanager
    def launch(self, inputs, notes, api, dispatch):
        settings = self.settings
        config = settings['model_isolation']
        policy = {'model': {'model': self.model, 'reasoning_effort': self.effort}}
        prompt = inputs.parent / 'prompt.txt'
        prompt.write_text(INSTRUCTION)
        with clean_codex_home(prefix='regen-planner-private-', require_auth=provider_requires_auth(settings),
                              forbidden_roots=(inputs, notes, api)) as auth:
            prepare_provider_home(auth.home, settings, reasoning_effort=self.effort)
            isolation = ModelIsolation(base=auth.base, client=settings['codex_bin'], cwd=notes,
                                       home=auth.home, image=config['image'], proxy=config.get('transport_proxy'),
                                       **provider_isolation_options(settings))
            isolation.name = 'regen-model-' + dispatch
            closed = False
            auth.require_stopped(lambda: closed)
            guard = None
            try:
                guard = subprocess.Popen([
                    sys.executable, '-m', 'regen.planning.planner_owner_guard', '--private', str(auth.base),
                    '--owner', str(os.getpid()), '--identity', owner_identity(os.getpid()),
                    '--container', isolation.name], cwd=Path(__file__).resolve().parents[2],
                    stdin=subprocess.DEVNULL, start_new_session=True)
                deadline = time.monotonic() + 5
                while not (auth.base / 'guardian.ready').exists():
                    if guard.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError('No model process guardian')
                    time.sleep(.02)
                (inputs.parent / 'isolation.json').write_text(json.dumps(isolation.evidence()))
                tool = Path(__file__).resolve().parents[1] / 'construction' / 'agent_tools.py'
                argv = container_command(settings, policy, inputs, notes, api, isolation, tool=tool)
                with prompt.open('rb') as source:
                    yield argv, source
            finally:
                isolation.close()
                closed = True
                if guard is not None:
                    guard.terminate()
                    guard.wait(timeout=5)
