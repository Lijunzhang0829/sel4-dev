"""Explicit generic-agent continuation through verified workspace forks.

Never edits a source run or replays its pending tool calls. A new provider thread
receives workspace state; it is not a recovery of the vanished ephemeral thread.
"""
import hashlib
import json
import shutil
import fcntl
from contextlib import contextmanager, nullcontext, ExitStack
from pathlib import Path
from regen.execution.proof_commits import durable,digest
from regen.infrastructure.incremental_log import read_artifact,write_artifact,copy_logged_file,find_root
from regen.infrastructure.experiment_ledger import Ledger


_OVERLOAD_007_MIGRATION = {
    'migration_id': 'codex-007-terminal-overload-clock-repair-v1',
    'source_application_sha256': '3c0186eafd9769852942eab92ac499e78d5de2277a120857332eaabcdb13bd1d',
    'source_session_sha256': '1892de028d58889e57c60ec6ae960facedf2868bde1f326018a790e7d71cd999',
    'repaired_session_sha256': 'f91513e5aa0d9b7ff9633b79683b3709416723d0b61f5cfb722a63781ca43a63',
    'source_last_event_id': '3f98e45714093858423c66be32a07b4af67444abed51cc1f5bec0084f4c1f52a',
    'source_checkpoint_event_id': '527b6fa6ca2f948762cb953aeb121ecb6c425af17dee50819d7b663d35de46de',
    'source_clock_error_event_id': '88ed0f0731525baadd57d1bae6bfeaa75b0bcd359e9f80fb4b21b447bec8f5c0',
}

_CREFINE_POOL_MIGRATION_ID='codex-crefine-one-of-two-native-slots-20261020-v1'
_CREFINE_POOL_SOURCE_APPLICATION='77a7c514ad7e0b06a604cc662df43a2fc5b599e18864eaed6b8d74b5cd3fd304'
_CREFINE_WORKSPACE_REPAIR_SOURCE_APPLICATION='7ddfd53d00750a1350f5b6d918aec438dea7bcaf1d5293560b3d84504e1a1c28'
_CREFINE_LOCALE_REPAIR_SOURCE_APPLICATION='df4d70a453eec87eae8514cab736f8de6207c196d0e7fd008854b75bfa219d26'
_CREFINE_LOCALE_REPAIR_CHECKER='2e5d99c6c0e670ff8c7375a04189c0d0aa85338e450c05cafdd670af38d10372'


def _implementation_files(project, *, include_preparation=False):
    package=Path(project)/'regen'
    files=[p for folder in ('execution','planning','infrastructure','analysis')
        for p in (package/folder).iterdir() if p.suffix in {'.py','.ML','.sh'}]
    files.append(package/'tools/generic_serial_application.py')
    if include_preparation:
        files.extend([package/'preparation'/'checker_context.py',
                      package/'preparation'/'planning_input.py'])
    return {str(p.relative_to(package)):hashlib.sha256(p.read_bytes()).hexdigest()
        for p in files}


def _audited_locale_audit_repair(source, old_config, config, history, source_application_root):
    """Allow this audited native fact-name repair, preserving every old result."""
    if (Path(source).name != 'codex-crefine-owner-blind-sol-xhigh-effective48h-planning-included-fresh-20261025-001'
            or old_config.get('application_sha256') != _CREFINE_LOCALE_REPAIR_SOURCE_APPLICATION
            or old_config.get('budget_mode') != 'effective-time'
            or not source_application_root or not history.rows
            or history.rows[-1]['kind'] != 'experiment_paused'):
        raise ValueError('not the audited paused owner-blind Codex locale repair source')
    old_files=_implementation_files(source_application_root)
    new_files=_implementation_files(Path(__file__).resolve().parents[2])
    if (set(old_files) != set(new_files)
            or digest(old_files) != old_config['application_sha256']
            or digest(new_files) != config['application_sha256']):
        raise ValueError('locale repair application manifest mismatch')
    changed={name for name in old_files if old_files[name] != new_files[name]}
    if (changed != {'execution/batch_checker.ML', 'infrastructure/incremental_log.py', 'infrastructure/generic_continuation.py',
                    'tools/generic_serial_application.py'}
            or old_files['execution/batch_checker.ML'] != '58b3287e0dce172e3bc43ad9968094c43fc3546f855eac2431f16f7b4394f2ec'
            or new_files['execution/batch_checker.ML'] != _CREFINE_LOCALE_REPAIR_CHECKER
            or old_files['infrastructure/incremental_log.py'] != 'aceca00294facc7338df06cabc4603441824509de1ebce8de430d16e408e5218'
            or new_files['infrastructure/incremental_log.py'] != '100b827467855dbfb29977d23a2ec27521f7143ab15b0628807376ad9b65a8e3'):
        raise ValueError('locale repair changed unrelated or unaudited executable code')
    excluded={'run_id','application_sha256'}
    if ({k:v for k,v in old_config.items() if k not in excluded}
            != {k:v for k,v in config.items() if k not in excluded}):
        raise ValueError('locale repair changed frozen experiment settings')
    return {'migration_id':'codex-crefine-native-locale-audit-20261025-v4',
        'source_application_sha256':old_config['application_sha256'],
        'new_application_sha256':config['application_sha256'],
        'source_last_event_id':history.rows[-1]['event_id'],
        'changed_files':sorted(changed),
        'source_files':{name:old_files[name] for name in sorted(changed)},
        'new_files':{name:new_files[name] for name in sorted(changed)},
        'policy':'resolve only newly generated native facts; preserve exact plan, drafts, '
                 'proof journals, charged planning/generation time and costs; '
                 'new provider thread; no pending call replay; no GREEN without full recheck'}


def _audited_overload_migration(source, old_config, config, history):
    """One exact 007 diagnostic continuation; never reclassify its old ledger."""
    expected=_OVERLOAD_007_MIGRATION
    if (Path(source).name!='codex-sol-medium-active-wall-48h-007'
            or old_config.get('application_sha256')!=expected['source_application_sha256']
            or config.get('budget_mode')!='active-wall'
            or history.rows[-1]['event_id']!=expected['source_last_event_id']
            or history.rows[-1]['kind']!='experiment_paused'
            or history.rows[-1]['data'].get('reason')!='effective_clock_evidence_error'):
        raise ValueError('continuation binding differs: application_sha256 (not audited 007 overload migration)')
    checkpoint=next((r for r in reversed(history.rows)
        if r['kind']=='time_budget_checkpoint'),None)
    clock_error=next((r for r in reversed(history.rows)
        if r['kind']=='generation_clock_untrusted'),None)
    if (checkpoint is None or checkpoint['event_id']!=expected['source_checkpoint_event_id']
            or checkpoint['data'].get('boundary')!='close'
            or clock_error is None or clock_error['event_id']!=expected['source_clock_error_event_id']
            or clock_error['data']['evidence'].get('reason')!='session_stopped_with_open_model_item'):
        raise ValueError('audited overload checkpoint or evidence differs')
    source_files=_implementation_files(Path(source).parent/'project')
    repaired_files=_implementation_files(Path(__file__).resolve().parents[2])
    if (set(source_files)!=set(repaired_files)
            or source_files.get('infrastructure/codex_workspace_session.py')!=expected['source_session_sha256']
            or repaired_files.get('infrastructure/codex_workspace_session.py')!=expected['repaired_session_sha256']
            or digest(source_files)!=old_config['application_sha256']
            or digest(repaired_files)!=config['application_sha256']):
        raise ValueError('audited overload source or repair differs')
    changed={name for name in source_files if source_files[name]!=repaired_files[name]}
    if changed!={'infrastructure/codex_workspace_session.py',
                 'infrastructure/generic_continuation.py'}:
        raise ValueError('audited overload migration changed unrelated executable code')
    return {'migration_id':expected['migration_id'],
        'source_application_sha256':old_config['application_sha256'],
        'repaired_application_sha256':config['application_sha256'],
        'source_session_sha256':expected['source_session_sha256'],
        'repaired_session_sha256':expected['repaired_session_sha256'],
        'source_last_event_id':expected['source_last_event_id'],
        'source_checkpoint_event_id':expected['source_checkpoint_event_id'],
        'source_clock_error_event_id':expected['source_clock_error_event_id'],
        'changed_files':sorted(changed),
        'policy':'retain all old events, proofs, tokens and 105895.31 charged seconds; new thread; no pending call replay'}


_REFINE_PUBLICATION_SOURCE = Path('/data/zljj/vero-a-unified/refine-codex-owner-blind-astra-low48h-20261128-002/run')



_REFINE_ID_SOURCE = Path('/data/zljj/vero-a-unified/refine-codex-owner-blind-astra-low48h-20261128-002/run-renewed-login')
_REFINE_ID_MIGRATION = 'refine-002-nested-workspace-id-v1'
_REFINE_ID_APP = '926d2f9bd6456434af8d7392a76389de176fcfe3ac5e12f4e5fe7579d0f8e34d'
_REFINE_ID_TAIL = 'f1baae29d6c257d9a3e2ff5df4ca1741220927ffce5c232ea35200f950d93d39'
_REFINE_ID_CLOSE = 'c0374ad3e1d50b9edef6c24ea5036cc36aa407a81ac516e26669db3f4dd893ee'
_REFINE_ID_PLAN = 'f4bc604de970ac6f256509e6417aea38ff7fb44becd0322f5f92f5fba03d6201'
_REFINE_ID_SECONDS = 27215.738786654547
_REFINE_ID_FACTS = {
    'current_valid_contract_ids': (63, '5f53ad0ff32160b0ccb0aaf5adff016595de1a2866da26a92f4ce7d3879823c1'),
    'current_valid_helper_ids': (9, '73811f1ec4ad29912ab0fe6d4286fffe0b58d88fc9ecfa793be41bce477fb7a3'),
    'current_valid_sealed_theories': (0, '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945'),
}
_REFINE_ID_COST = {
    'usage_by_thread': 'ed22650946dff176b56e0bebe1cc396df69dd09398b4b58a025ac900ec0559b3',
    'usage_accounting': '55404f90ac758c9ac70f69f3ac15f675c6e73cd16c847eb505b973de2655c975',
    'cost_intervals': '2fe6ce2bf40870d862100ef4d660756ab9fe501e41cec8297f21a20172209fdb',
}


def _refine_id_workspace_facts(workspace):
    """Project the last commit in each journal after the normal fork's full validation."""
    found = {k: set() for k in _REFINE_ID_FACTS}
    for directory in (workspace / 'theories').iterdir():
        commits = sorted((directory / 'acceptance/commits').glob('*.json'))
        if not commits:
            continue
        state = read_artifact(commits[-1])['state']
        theory = state['graph']['theory']
        if state['status'] == 'sealed':
            found['current_valid_sealed_theories'].add(theory)
        for node in state['graph']['nodes']:
            uid = node['id']
            if uid not in state['proofs']:
                continue
            if node['role'] == 'contract':
                found['current_valid_contract_ids'].add(uid)
            else:
                found['current_valid_helper_ids'].add('helper:' + theory + ':' + uid)
    if {k: (len(v), digest(sorted(v))) for k, v in found.items()} != _REFINE_ID_FACTS:
        raise ValueError('Refine ID migration: workspace accepted identities or publication differs')


def _refine_id_admission(source, root, old_config, config, history, result):
    migrate_file = 'infrastructure/generic_continuation.py'
    if (source != _REFINE_ID_SOURCE or root.parent != source.parent or config['run_id'] != root.name
            or old_config.get('application_sha256') != _REFINE_ID_APP
            or result.get('status') != 'paused' or result.get('passed') is not False
            or result.get('stop_reason') != 'provider_recovery_window_exhausted'
            or result.get('resumable') is not True or result.get('recovery_requires_reconciliation') is not False
            or any(result.get(k) for k in ('cleanup_error','clock_cleanup_error','accounting_error'))
            or len(history.rows) != 5438 or history.rows[-1]['kind'] != 'experiment_paused'
            or history.rows[-1]['event_id'] != _REFINE_ID_TAIL):
        raise ValueError('Refine ID migration: source, terminal state, or destination differs')
    config_keys = set(old_config) | set(config)
    if (set(old_config) != set(config)
            or any(old_config[k] != config[k] for k in config_keys - {'run_id','application_sha256'})):
        raise ValueError('Refine ID migration: frozen experiment settings differ')
    previous = next(r for r in reversed(history.rows) if r['kind'] == 'time_budget_checkpoint')
    clock = previous['data']['state']
    if (previous['event_id'] != _REFINE_ID_CLOSE or previous['data']['boundary'] != 'close'
            or clock['policy'] != 'normal-wall-minus-confirmed-interruptions-v1'
            or clock['seconds'] != 172800 or clock['effective_seconds'] != _REFINE_ID_SECONDS
            or clock['paused'] is not True or clock['finished'] or clock['gate_open']
            or clock.get('unclean_recoveries') or clock['reason'] != result['stop_reason']
            or result['generation_clock'].get('accounting_complete') is not True
            or result['generation_clock']['effective_seconds'] != _REFINE_ID_SECONDS):
        raise ValueError('Refine ID migration: source budget checkpoint differs')
    summary = read_artifact(source / 'experiment-summary.json')
    if (any((len(summary[k]), digest(summary[k])) != v for k,v in _REFINE_ID_FACTS.items())
            or any(digest(summary[k]) != v for k,v in _REFINE_ID_COST.items())):
        raise ValueError('Refine ID migration: accepted identities or recorded cost history differs')
    plan = read_artifact(source / 'current-plan.json')
    old_workspace = source / 'proof-runs' / '0001'
    if (digest(plan) != _REFINE_ID_PLAN or plan['run'] != str(old_workspace)
            or read_artifact(old_workspace / 'run.json')['run_id'] != '0001'):
        raise ValueError('Refine ID migration: expected inherited plan and workspace ID collision')
    _refine_id_workspace_facts(old_workspace)
    old = _implementation_files(source.parent / 'application-recovery')
    new = _implementation_files(Path(__file__).resolve().parents[2])
    if (set(old) != set(new) or digest(old) != _REFINE_ID_APP
            or digest(new) != config['application_sha256']
            or {k for k in old if old[k] != new[k]} != {migrate_file}
            or old[migrate_file] != '7b989f3980780e3af20b934594bc21d432fe0b49e79356a7eafeb848b31ce7c9'):
        raise ValueError('Refine ID migration: executable manifest mismatch')
    return dict(migration_id=_REFINE_ID_MIGRATION, source_last_event_id=_REFINE_ID_TAIL,
                source_checkpoint_event=_REFINE_ID_CLOSE, source_plan_sha256=_REFINE_ID_PLAN,
                source_application_sha256=digest(old), new_application_sha256=digest(new),
                changed_files=[migrate_file], source_file_sha256=old[migrate_file],
                new_file_sha256=new[migrate_file], charged_seconds=_REFINE_ID_SECONDS,
                source_workspace_id='0001', new_workspace_id='continuation-' + digest(str(root / 'proof-runs' / '0001')),
                source_proof_identities=_REFINE_ID_FACTS, source_cost_digests=_REFINE_ID_COST)


def _audited_refine_publication_repair(source, old_config, config, history, result):
    """A single cleanly paused, unaccepted Refine plan can restart after a lock fix."""
    if (source != _REFINE_PUBLICATION_SOURCE
            or old_config.get('application_sha256') != '8b37fae110b4e8e6f925132be5fec5e0ec98558eea2c69b6e3e4dd6f8b027a24'
            or old_config.get('budget_mode') != 'normal-runtime'
            or result.get('status') != 'paused' or result.get('stop_reason') != 'infrastructure_error'
            or result.get('resumable') is not True or result.get('recovery_requires_reconciliation') is not False
            or len(history.rows) != 53 or history.rows[-1]['kind'] != 'experiment_paused'
            or history.rows[-1]['event_id'] != '7791d3613660edffff2d9314850448a28aaa5d532dd2015cc40d41297e060560'):
        raise ValueError('source is not the audited paused Refine startup')
    checkpoint = next(row for row in reversed(history.rows) if row['kind'] == 'time_budget_checkpoint')
    clock = checkpoint['data']['state']
    if (checkpoint['data']['boundary'] != 'close' or not clock['paused'] or clock['finished']
            or clock['gate_open'] or clock.get('unclean_recoveries')
            or clock['seconds'] != 172800 or clock['policy'] != 'normal-wall-minus-confirmed-interruptions-v1'
            or clock['effective_seconds'] != 527.267253943719
            or any(row['kind'] in {'plan_accepted', 'proof_commit', 'time_budget_green', 'integrated'}
                   for row in history.rows) or (source/'current-plan.json').exists()
            or any(source.glob('proof-runs/*/theories/*/acceptance/commits/*.json'))):
        raise ValueError('Refine startup checkpoint or proof authority differs')
    if ({k:v for k,v in old_config.items() if k not in {'run_id','application_sha256'}}
            != {k:v for k,v in config.items() if k not in {'run_id','application_sha256'}}):
        raise ValueError('Refine startup migration changed experiment settings')
    old = _implementation_files(source.parent/'application')
    new = _implementation_files(Path(__file__).resolve().parents[2])
    agent = 'planning/generic_codex_agent.py'
    recovery = 'infrastructure/generic_continuation.py'
    if (set(old) != set(new) or digest(old) != old_config['application_sha256']
            or digest(new) != config['application_sha256']
            or {k for k in old if old[k] != new[k]} != {agent, recovery}
            or old[agent] != 'ffa4c3e11b5748e6b1401d1defa670988dd1c58bc6c91ba0e39ff865a40c1708'
            or new[agent] != '0df28de5aecdf748e97ec0bb8248292dcb5833fd033a410399859d3634225938'
            or old[recovery] != 'e3d022d2b6fa1b34d9135c67aedf21b19955705aef289b9fa9d84cff3f2c76a5'):
        raise ValueError('Refine startup migration changed unaudited executable sources')
    return {'migration_id':'refine-codex-plan-publication-lock-20261128',
        'source_application_sha256':digest(old), 'new_application_sha256':digest(new),
        'source_last_event_id':history.rows[-1]['event_id'], 'source_checkpoint_event':checkpoint['event_id'],
        'charged_seconds':clock['effective_seconds'], 'changed_files':sorted([agent,recovery]),
        'policy':'retain the entire original event and budget history; restart unaccepted initialization'}


def _audited_crefine_pool_migration(source, old_config, config, history,
                                   source_application_root):
    """Permit only the authorized 004 admission change in a new continuation."""
    old_dir='/data/zljj/vero-a-unified/experiment-stability-20261015-005/shared-native-slots'
    new_dir=('/data/zljj/vero-a-unified/crefine-preparation-20261017-001/'
             'runtime/shared-native-slots-2-20261019')
    if (Path(source).name!='codex-crefine-sol-medium-effective48h-004'
            or old_config.get('application_sha256')!=_CREFINE_POOL_SOURCE_APPLICATION
            or old_config.get('budget_mode')!='effective-time'
            or history.rows[-1]['kind']!='experiment_paused'
            or not source_application_root):
        raise ValueError('not the audited paused CRefine resource migration source')
    expected_old={'native_slots':1,'shared_host_lock_dir':old_dir,
        'shared_host_slots':1,'shared_host_cleanup_timeout':30}
    expected_new={**expected_old,'shared_host_lock_dir':new_dir,'shared_host_slots':2}
    if (any(old_config.get(k)!=v for k,v in expected_old.items())
            or any(config.get(k)!=v for k,v in expected_new.items())):
        raise ValueError('resource migration must only move Codex into the shared two-slot pool')
    old_files=_implementation_files(source_application_root,include_preparation=True)
    new_files=_implementation_files(Path(__file__).resolve().parents[2],include_preparation=True)
    if (set(old_files)!=set(new_files)
            or digest(old_files)!=old_config['application_sha256']
            or digest(new_files)!=config['application_sha256']):
        raise ValueError('resource migration application manifest mismatch')
    changed={name for name in old_files if old_files[name]!=new_files[name]}
    if changed!={'tools/generic_serial_application.py',
                 'infrastructure/generic_continuation.py'}:
        raise ValueError('resource migration changed unrelated executable code')
    return {'migration_id':_CREFINE_POOL_MIGRATION_ID,
        'source_application_sha256':old_config['application_sha256'],
        'new_application_sha256':config['application_sha256'],
        'source_last_event_id':history.rows[-1]['event_id'],
        'changed_files':sorted(changed),
        'old_resources':expected_old,'new_resources':expected_new,
        'source_files':{name:old_files[name] for name in sorted(changed)},
        'new_files':{name:new_files[name] for name in sorted(changed)},
        'policy':'preserve source proofs, effective clock and token ledger; new provider thread'}


def _audited_crefine_workspace_repair(source, old_config, config, history,
                                     source_application_root):
    """One infrastructure repair; never rewrite prior evidence or costs."""
    if (Path(source).name!='codex-crefine-sol-xhigh-effective48h-planning-included-fresh-20261024-001'
            or old_config.get('application_sha256')!=_CREFINE_WORKSPACE_REPAIR_SOURCE_APPLICATION
            or old_config.get('budget_mode')!='effective-time'
            or not source_application_root or not history.rows
            or history.rows[-1]['kind']!='experiment_paused'
            or history.rows[-1]['data'].get('reason')!='infrastructure_error'):
        raise ValueError('not the audited paused CRefine workspace repair source')
    old_files=_implementation_files(source_application_root)
    new_files=_implementation_files(Path(__file__).resolve().parents[2])
    if (set(old_files)!=set(new_files)
            or digest(old_files)!=old_config['application_sha256']
            or digest(new_files)!=config['application_sha256']):
        raise ValueError('workspace repair application manifest mismatch')
    changed={name for name in old_files if old_files[name]!=new_files[name]}
    expected={'tools/generic_serial_application.py',
              'infrastructure/generic_continuation.py',
              'infrastructure/codex_workspace_session.py'}
    if changed!=expected:
        raise ValueError('workspace repair changed unrelated executable code')
    excluded={'run_id','application_sha256','workspace_progress_policy'}
    if (config.get('workspace_progress_policy')!='disabled-global-time-budget-v1'
            or {k:v for k,v in old_config.items() if k not in excluded}
                !={k:v for k,v in config.items() if k not in excluded}):
        raise ValueError('workspace repair changed frozen experiment settings')
    return {'migration_id':'codex-crefine-xhigh-workspace-recovery-20261024-v1',
        'source_application_sha256':old_config['application_sha256'],
        'new_application_sha256':config['application_sha256'],
        'source_last_event_id':history.rows[-1]['event_id'],
        'changed_files':sorted(changed),
        'source_files':{name:old_files[name] for name in sorted(changed)},
        'new_files':{name:new_files[name] for name in sorted(changed)},
        'workspace_progress_policy':config['workspace_progress_policy'],
        'policy':'disable progress and duplicate-result stopping in global time budgets; '
                 'surface ResourceBudgetError as infrastructure failure; preserve all '
                 'historical costs, accepted plan and verified workspace; new provider '
                 'thread; no pending tool replay'}


@contextmanager
def exclusive_run(root, *, source=False):
    """One writer, or one stable recovery reader, per time-budget run."""
    path=Path(root)/'effective-run.lock'
    if source and not path.is_file():
        raise ValueError('source lacks effective-run ownership lock; explicit reconciliation required')
    with path.open('a+b') as stream:
        try:
            fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('experiment source/output still has an active owner') from error
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(),fcntl.LOCK_UN)


@contextmanager
def continuation_ownership(source):
    """Hold the complete explicit continuation lineage, not a broad directory.

    Locks live until the caller finishes its resumed run. This prevents two fresh
    output directories from each spending the same inherited budget concurrently,
    including when their immediate source directories differ.
    """
    lineage=[];seen=set();current=Path(source).resolve()
    while True:
        if current in seen:raise ValueError('cyclic continuation lineage')
        if len(lineage)>=128:raise ValueError('continuation lineage exceeds safe lock depth')
        seen.add(current);lineage.append(current)
        launch=read_artifact(current/'launch.json')
        if launch['config'].get('budget_mode') not in ('normal-runtime','effective-time','active-wall'):
            raise ValueError('legacy inactivity history cannot be migrated to a time budget')
        origin_path=current/'continuation-origin.json'
        if not origin_path.exists():break
        origin=read_artifact(origin_path)
        previous=origin.get('source_root')
        if not isinstance(previous,str) or not Path(previous).is_absolute():
            raise ValueError('continuation lineage requires an absolute source root')
        current=Path(previous).resolve()
    with ExitStack() as held:
        # A fixed ordering and nonblocking acquisition avoid lock-order deadlocks.
        for path in sorted(lineage):held.enter_context(exclusive_run(path,source=True))
        yield tuple(lineage)


def prepare(root, source, dataset, config, inactivity_seconds, *, restore_before_revision=None,
            effective_seconds=None, wall_seconds=None, resume_authorization=None, _source_locked=False,
            resource_pool_migration=False, source_application_root=None, workspace_recovery_repair=False,
            native_audit_repair=False):
    effective=config.get('budget_mode') in ('normal-runtime','effective-time','active-wall')
    if effective and (not isinstance(resume_authorization,str) or not resume_authorization.strip()):
        raise ValueError('effective-time continuation requires explicit resume authorization')
    launch=read_artifact(Path(source)/'launch.json')
    if effective and launch['config'].get('budget_mode')!=config.get('budget_mode'):
        if launch['config'].get('budget_mode') not in ('normal-runtime','effective-time','active-wall'):
            raise ValueError('legacy inactivity history cannot be migrated to a time budget')
        raise ValueError('continuation time-budget mode differs')
    with continuation_ownership(source) if effective and not _source_locked else nullcontext():
        return _prepare(root,source,dataset,config,inactivity_seconds,
            restore_before_revision=restore_before_revision,effective_seconds=effective_seconds,
            wall_seconds=wall_seconds,resume_authorization=resume_authorization,
            resource_pool_migration=resource_pool_migration,
            workspace_recovery_repair=workspace_recovery_repair,
            native_audit_repair=native_audit_repair,
            source_application_root=source_application_root)


def _prepare(root, source, dataset, config, inactivity_seconds, *, restore_before_revision=None,
             effective_seconds=None, wall_seconds=None, resume_authorization=None,
             resource_pool_migration=False, source_application_root=None, workspace_recovery_repair=False,
             native_audit_repair=False):
    root,source,dataset=Path(root).resolve(),Path(source).resolve(),Path(dataset).resolve()
    if root==source or root.is_relative_to(source):raise ValueError('continuation needs a separate output root')
    launch=read_artifact(source/'launch.json');old_config=launch['config']
    if Path(launch['dataset']).resolve()!=dataset:raise ValueError('continuation dataset differs')
    for key in ('model','effort','threads','transport_idle_timeout','preflight_seconds','check_timeout','candidate_timeout'):
        if config[key]!=old_config[key]:raise ValueError('continuation config differs: '+key)
    effective=config.get('budget_mode') in ('normal-runtime','effective-time','active-wall')
    if effective:
        budget_key='wall_seconds' if config['budget_mode'] in ('active-wall','normal-runtime') else 'effective_seconds'
        requested_seconds=wall_seconds if budget_key=='wall_seconds' else effective_seconds
        if launch.get(budget_key)!=requested_seconds:
            raise ValueError('continuation base effective budget differs; use an explicit extension')
        for key in ('budget_mode','time_budget_policy','model_config_sha256','planning_input_sha256'):
            if not config.get(key) or config[key]!=old_config.get(key):
                raise ValueError('continuation binding differs: '+key)
        if bool(config.get('include_planning_time',False)) != bool(
                old_config.get('include_planning_time',False)):
            raise ValueError('continuation binding differs: include_planning_time')
    elif launch['inactivity_seconds']!=inactivity_seconds:
        raise ValueError('continuation inactivity policy differs')
    for key in ('inactivity_policy','provider_retry_limit','native_slots','resident_limit',
                'native_cpus','native_memory_mb','native_pids_limit','provider_build_timeout',
                'shared_host_lock_dir','shared_host_slots','shared_host_cleanup_timeout'):
        if resource_pool_migration and key in ('shared_host_lock_dir','shared_host_slots'):
            continue
        if config.get(key)!=old_config.get(key):
            raise ValueError('continuation policy differs: '+key)
    result=(read_artifact(source/'result.json') if (source/'result.json').exists() else
            {'passed':False,'error':{'message':'unclean shutdown; resume from verified journals'}}) if effective else read_artifact(source/'result.json')
    if result.get('passed'):raise ValueError('completed experiment does not need continuation')
    first=read_artifact(next(iter(sorted((source/'events').glob('*.json')))))
    history=Ledger(source,first['run_id'])
    migration=None
    if native_audit_repair:
        if (not effective or not resume_authorization or resource_pool_migration
                or workspace_recovery_repair or restore_before_revision is not None):
            raise ValueError('native audit repair requires a separate authorized latest-state continuation')
        migration=_audited_locale_audit_repair(source,old_config,config,history,source_application_root)
    elif workspace_recovery_repair:
        if not effective or not resume_authorization or resource_pool_migration:
            raise ValueError('workspace repair requires a separate authorized effective-time continuation')
        migration=_audited_crefine_workspace_repair(source,old_config,config,history,
            source_application_root)
    elif resource_pool_migration:
        if not effective or not resume_authorization:
            raise ValueError('resource pool migration requires authorized effective-time continuation')
        migration=_audited_crefine_pool_migration(source,old_config,config,history,
            source_application_root)
    elif (effective and source == _REFINE_PUBLICATION_SOURCE
          and config.get('application_sha256') != old_config.get('application_sha256')):
        if not resume_authorization or restore_before_revision is not None:
            raise ValueError('Refine startup migration requires an authorized latest-state continuation')
        migration=_audited_refine_publication_repair(source,old_config,config,history,result)
    elif effective and source == _REFINE_ID_SOURCE and config.get('application_sha256') != old_config.get('application_sha256'):
        if not resume_authorization or restore_before_revision is not None:
            raise ValueError('Refine workspace-ID migration requires authorized latest-state continuation')
        migration = _refine_id_admission(source,root,old_config,config,history,result)
    elif effective and config.get('application_sha256')!=old_config.get('application_sha256'):
        migration=_audited_overload_migration(source,old_config,config,history)
    if not history.rows or (not effective and history.rows[-1]['kind']!='experiment_finished'):
        raise ValueError('source experiment has no terminal ledger event')
    if effective:
        states=[r for r in history.rows if r['kind']=='time_budget_checkpoint']
        if not states:
            raise ValueError('source lacks persisted effective-time checkpoint; cannot reset elapsed time')
    elif config.get('inactivity_policy'):
        states=[r for r in history.rows if r['kind']=='theory_activity_state']
        if not states or states[-1]['data'].get('boundary')!='close':
            raise ValueError('effective clock has unobserved shutdown tail; explicit reconciliation required')
    hidden=[]
    if (source/'continuation-origin.json').exists():hidden=read_artifact(source/'continuation-origin.json').get('hidden_event_ranges',[])
    visible=history.rows
    checkpoint=None
    if restore_before_revision is not None:
        cuts=[r for r in history.rows if r['kind']=='plan_revision_started' and r['data']['epoch']==restore_before_revision]
        if len(cuts)!=1:raise ValueError('rollback revision must identify exactly one event')
        cut=cuts[0]
        visible=[r for r in history.rows if r['sequence']<cut['sequence']]
        previous=[r for r in visible if r['kind']=='plan_accepted']
        if not previous:raise ValueError('rollback has no preceding accepted plan')
        current={k:previous[-1]['data'][k] for k in ('epoch','run','plan_id','allocation')}
        current['run']=str(source/'proof-runs'/f"{current['epoch']:04d}")
        hidden.append([cut['sequence'],history.rows[-1]['sequence']])
        checkpoint=rollback_checkpoint(Path(current['run']),current,visible,cut['time_unix'])
    elif (source/'current-plan.json').exists():
        current=read_artifact(source/'current-plan.json')
    elif effective:
        # Planning itself is restarted, not resumed from model fragments. Its
        # historical costs and time-budget journal remain immutable and charged.
        if any(r['kind']=='plan_accepted' for r in history.rows):
            raise ValueError('accepted plan pointer missing; explicit journal reconciliation required')
        current=None
    else:
        current=read_artifact(source/'current-plan.json')
    if current is None:
        return _prepare_unplanned(root,source,history,result,resume_authorization,config.get('budget_mode'),
            requested_seconds if effective else None, migration=migration)
    proof_source=Path(current['run']).resolve()
    if proof_source!=source/'proof-runs'/f"{current['epoch']:04d}":raise ValueError('unexpected current proof run location')
    accepted=[r for r in history.rows if r['kind']=='plan_accepted' and r['data']['epoch']==current['epoch']]
    inherited=False
    if (source/'continuation-origin.json').exists():
        origin=read_artifact(source/'continuation-origin.json')
        original={**current,'run':str(Path(origin['source_root'])/'proof-runs'/f"{current['epoch']:04d}")}
        inherited=digest(original)==origin.get('source_current_plan_sha256')
    keys=('plan_id','allocation') if restore_before_revision is not None or inherited else ('run','plan_id','allocation')
    if not accepted or any(accepted[-1]['data'][k]!=current[k] for k in keys):
        raise ValueError('current plan differs from accepted ledger event')
    # Copy exact logical events, preserving original hashes/timestamps/costs.
    # The continued ledger retains its experiment identity, not the folder name.
    if find_root(source/'launch.json') == source:
        # Copy immutable object bytes once; re-encoding every event fsyncs each
        # object and makes large-history recovery unnecessarily expensive.
        # The source Ledger above and destination Ledger below validate the
        # complete logical chain and referenced object hashes independently.
        if any((root/'log-objects').iterdir()):raise ValueError('continuation object destination is not empty')
        shutil.copytree(source/'log-objects',root/'log-objects',dirs_exist_ok=True)
        shutil.copytree(source/'events',root/'events')
    else:
        for row in history.rows:write_artifact(root/'events'/f"{row['sequence']:09d}.json",row,immutable=True)
    ledger=Ledger(root,history.run_id)
    if restore_before_revision is None:
        shutil.copytree(source/'plans',root/'plans',copy_function=copy_logged_file)
        if (source/'planning-draft.json').exists():copy_logged_file(source/'planning-draft.json',root/'planning-draft.json')
    else:
        for folder in sorted((source/'plans').iterdir()):
            if folder.is_dir() and folder.name.isdigit() and int(folder.name)<=current['epoch']:
                shutil.copytree(folder,root/'plans'/folder.name,copy_function=copy_logged_file)
        durable(root/'planning-draft.json',{'epoch':current['epoch'],'reason':'user-authorized restore; accepted plan locked'})
    from regen.execution.repository_execution import fork_workspace_continuation
    destination=root/'proof-runs'/f"{current['epoch']:04d}"
    from regen.infrastructure.incremental_log import logged_copy_batch
    with logged_copy_batch() if native_audit_repair else nullcontext():
        fork_workspace_continuation(proof_source,destination,checkpoint=checkpoint,
            run_id='continuation-' + digest(str(destination)))
        if migration and migration['migration_id'] == _REFINE_ID_MIGRATION:
            _refine_id_workspace_facts(destination)
    durable(root/'current-plan.json',{**current,'run':str(destination)},immutable=True)
    # Source epochs are references only, read at their original validated paths.
    references={str(r['data']['epoch']):r['data']['run'] for r in visible if r['kind']=='plan_accepted'}
    scopes=[r['data'] for r in visible if r['kind']=='scope']
    binding={'source_root':str(source),'source_ledger_run_id':history.run_id,
        'source_last_event_id':history.rows[-1]['event_id'],'source_event_count':len(history.rows),
        'source_current_plan_sha256':digest(current),'prior_proof_runs':references,
        'restored_scope':scopes[-1] if scopes else None,
        'recovery_mode':'new-provider-thread-from-verified-workspace',
        'old_thread_restored':False,'pending_tool_replayed':False,
        'reason':'explicit user authorization after infrastructure repair',
        'source_error':(result.get('error') or {}).get('message','').splitlines()[:1]}
    binding.update(hidden_event_ranges=hidden,restored_before_revision=restore_before_revision,
        restored_epoch=current['epoch'],visible_history_cutoff=visible[-1]['sequence'],
        plan_policy='locked-after-acceptance-v1')
    if effective:
        binding.update(budget_mode=config['budget_mode'],resume_authorization=resume_authorization,
            source_checkpoint_event=states[-1]['event_id'],time_budget_base_seconds=requested_seconds,
            source_clean_shutdown=history.rows[-1]['kind'] in ('experiment_finished','experiment_paused'))
    if restore_before_revision is not None:
        binding['source_error']=['User requested rollback before replanning; no post-cutoff proof content supplied.']
        durable(root/'restore-checkpoint.json',checkpoint,immutable=True)
    if migration:
        binding['implementation_migration']=migration['migration_id']
    durable(root/'continuation-origin.json',binding,immutable=True)
    if migration:
        ledger.append('implementation_migration',**migration)
    return ledger,binding


def _prepare_unplanned(root,source,history,result,authorization,budget_mode='effective-time',
                       budget_seconds=None, *, migration=None):
    """Restart unaccepted repository planning without erasing prior costs."""
    if any((root/'log-objects').iterdir()):raise ValueError('continuation object destination is not empty')
    if find_root(source/'launch.json')==source:
        shutil.copytree(source/'log-objects',root/'log-objects',dirs_exist_ok=True)
        shutil.copytree(source/'events',root/'events')
    else:
        for row in history.rows:write_artifact(root/'events'/f"{row['sequence']:09d}.json",row,immutable=True)
    ledger=Ledger(root,history.run_id)
    binding={'source_root':str(source),'source_ledger_run_id':history.run_id,
        'source_last_event_id':history.rows[-1]['event_id'],'source_event_count':len(history.rows),
        'restored_scope':None,'prior_proof_runs':{},'pending_tool_replayed':False,
        'old_thread_restored':False,'recovery_mode':'restart-unaccepted-repository-planning',
        'planning_restarted':True,'resume_authorization':authorization,'budget_mode':budget_mode,
        'time_budget_base_seconds':budget_seconds,
        'source_error':(result.get('error') or {}).get('message','').splitlines()[:1]}
    if migration:
        binding.update(implementation_migration=migration['migration_id'],
            source_checkpoint_event=migration['source_checkpoint_event'], source_clean_shutdown=True)
    durable(root/'continuation-origin.json',binding,immutable=True)
    if migration:
        ledger.append('implementation_migration',**migration)
    return ledger,binding


def prompt(binding):
    if binding.get('planning_restarted'):
        return ('\nThis is an authorized continuation. No repository plan was accepted. '
            'Restart repository planning if desired, or select the default proof workspace '
            'from the same frozen inputs. Do not resume incomplete '
            'planning or replay pending tools. Prior time/token costs remain charged.\n')
    repair_notice=('\nThe native fact-name audit was repaired for named locales. '
        'Prior completed_uncommitted results remain unaccepted. Inspect saved drafts '
        'and recheck candidates through the ordinary proof tools; only a fresh complete '
        'native audit may publish GREEN. No mathematical statements or proofs were '
        'changed by this infrastructure repair.\n'
        if binding.get('implementation_migration') in {
            'codex-crefine-native-locale-audit-20261025-v1',
            'codex-crefine-native-locale-audit-20261025-v2',
            'codex-crefine-native-locale-audit-20261025-v3',
            'codex-crefine-native-locale-audit-20261025-v4'} else '')
    return ('\nThis is an explicitly authorized continuation of the SAME experiment. '
        'Its accepted allocation, drafts, verified proofs, seals, notes and costs are retained. '
        'The previous ephemeral model thread ended and cannot be resumed; this is a new thread. '
        'Repository planning has already been accepted. Inspect experiment_status and workspace '
        'tools before editing; continue from current proofs rather than discarding the accepted plan. '
        'The accepted theory allocation and imports are now locked by user instruction. '
        'Do not replan, split or merge theories, or move contracts. Explore proofs and helpers '
        'only within their existing theories. Historical costs remain charged. '
        'Previous error: '+json.dumps(binding['source_error'])+'. '
        'No pending tool was replayed. Search limit remains 1..50 as in the shared A interface; '
        'invalid arguments now receive nonexecution feedback that you can correct.\n')+repair_notice


def rollback_checkpoint(proof_source,current,visible,cut_time):
    """Select accepted journal prefixes and only pre-cutoff draft/feedback files."""
    from regen.execution.shared_proof_workspace import SharedProofWorkspace
    ws=SharedProofWorkspace(proof_source)
    checkpoint={'source_run':str(proof_source),'theories':{}}
    for theory in current['allocation']:
        snap=ws._snapshot(theory)
        records=[r for r in visible if r['kind']=='proof_commit' and
            r['data'].get('epoch')==current['epoch'] and r['data']['theory']==theory]
        if snap is None:
            if records:raise ValueError('missing historical theory state')
            continue
        if not records or snap['commit_id']!=records[-1]['data']['commit_id']:
            raise ValueError('rollback theory has post-cutoff or unobserved commits: '+theory)
        selected={'commit_id':snap['commit_id']}
        directory=Path(snap['directory'])
        if snap['state']['status']!='sealed':
            draft=directory/'document/draft.thy'
            if draft.exists():
                if draft.stat().st_mtime>cut_time:raise ValueError('post-cutoff draft: '+theory)
                version=hashlib.sha256(draft.read_bytes()).hexdigest()
                saved=read_artifact(directory/'document/versions'/version/'source.json')
                if saved['source'].encode()!=draft.read_bytes():raise ValueError('draft/version mismatch')
                selected['draft_version']=version
            artifacts={}
            for path in (directory/'batch-requests').glob('*/*'):
                if not path.is_file():continue
                if path.stat().st_mtime>cut_time:raise ValueError('post-cutoff batch artifact')
                if int(path.parent.name)>snap['state'].get('batch_requests',0):raise ValueError('uncommitted batch artifact')
                artifacts[str(path.relative_to(directory))]=hashlib.sha256(path.read_bytes()).hexdigest()
            selected['artifacts']=artifacts
        checkpoint['theories'][theory]=selected
    return checkpoint
