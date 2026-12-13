"""Dynamic caller-bound visibility and usage_mode computation (never cached)."""


def would_introduce_import_cycle(import_graph: dict[str, set[str]], *,
                                 consumer_theory: str, provider_theory: str) -> bool:
    """Return True if allowing `consumer_theory` to import `provider_theory` creates a cycle."""
    if consumer_theory == provider_theory:
        return True
    # Cycle exists iff consumer_theory is reachable from provider_theory's imports.
    stack = [provider_theory]
    visited = set()
    while stack:
        cur = stack.pop()
        if cur == consumer_theory:
            return True
        if cur in visited:
            continue
        visited.add(cur)
        for nxt in import_graph.get(cur, ()):
            if nxt not in visited:
                stack.append(nxt)
    return False


def compute_generated_usage(artifact: dict, exports_for_revision: list[dict], *,
                            caller_ctx: dict, import_graph: dict[str, set[str]]) -> dict:
    """Compute real-time `usage_mode` for one generated Library artifact relative to caller."""
    entry_kind = artifact['entry_kind']
    provider_theory = artifact['theory_id']
    caller_theory = caller_ctx['theory_id']

    # Unproved generalization candidates and Isar subgoal snippets are NEVER direct theorems
    if entry_kind in {'isar_subgoal', 'generalization_candidate'}:
        return {
            'usage_mode': 'adapt_locally_only',
            'can_reference_theorem_directly': False,
            'import_option': None,
            'bound_export': None,
            'usage_notice': (
                'Subgoal snippet or unverified candidate; expand and prove locally.'
            ),
        }

    proof_rev = artifact.get('proof_revision_id')
    if provider_theory == caller_theory:
        same_rev = (
            proof_rev is not None
            and caller_ctx.get('accepted_revisions', {}).get(artifact['entry_id']) == proof_rev
            and int(artifact.get('context_revision', -1)) == int(caller_ctx.get('context_revision', -2))
        )
        in_prefix = True
        target_id = caller_ctx.get('target_entry_id')
        order = caller_ctx.get('entry_order') or []
        if target_id and target_id in order and artifact['entry_id'] in order:
            in_prefix = order.index(artifact['entry_id']) < order.index(target_id)
        if same_rev and in_prefix:
            return {
                'usage_mode': 'direct_local_fact',
                'can_reference_theorem_directly': True,
                'import_option': None,
                'bound_export': None,
                'usage_notice': 'Current-theory Local GREEN prefix fact; directly usable in proof.',
            }
        return {
            'usage_mode': 'adapt_locally_only',
            'can_reference_theorem_directly': False,
            'import_option': None,
            'bound_export': None,
            'usage_notice': 'Historical or downstream local proof; adapt locally rather than referencing directly.',
        }

    # Cross-theory generated artifact
    bindings_by_theory = {
        b['theory']: b for b in caller_ctx.get('provider_bindings', ()) if isinstance(b, dict) and b.get('theory')
    }
    bound = bindings_by_theory.get(provider_theory)
    if bound is not None:
        matching_exports = [e for e in exports_for_revision if e['seal_id'] == bound.get('seal_id')]
        if matching_exports:
            exp0 = matching_exports[0]
            return {
                'usage_mode': 'direct_imported_fact',
                'can_reference_theorem_directly': True,
                'import_option': None,
                'bound_export': {
                    'provider_theory': provider_theory,
                    'direct': bound.get('direct', True),
                    'checkpoint_theory': exp0['checkpoint_theory'],
                    'import_name': exp0['import_name'],
                    'seal_id': exp0['seal_id'],
                    'exported_canonical_name': exp0['exported_canonical_name'],
                    'fact_index': exp0['fact_index'],
                },
                'usage_notice': f'Certified export already imported via {exp0["import_name"]}.',
            }
        # Caller is pinned to a different seal version of provider_theory!
        return {
            'usage_mode': 'adapt_locally_only',
            'can_reference_theorem_directly': False,
            'import_option': None,
            'bound_export': None,
            'usage_notice': (
                f'Caller imports a different certified version ({bound.get("seal_id")}) of {provider_theory}; '
                'adapt script locally.'
            ),
        }

    # Not yet imported by caller: check if certified export exists and is acyclic
    if exports_for_revision and not would_introduce_import_cycle(
        import_graph, consumer_theory=caller_theory, provider_theory=provider_theory
    ):
        # Use latest certified export for this proof_revision_id
        exp0 = exports_for_revision[-1]
        return {
            'usage_mode': 'importable_certified_fact',
            'can_reference_theorem_directly': False,
            'import_option': {
                'provider_theory': provider_theory,
                'checkpoint_theory': exp0['checkpoint_theory'],
                'import_name': exp0['import_name'],
                'seal_id': exp0['seal_id'],
                'exported_canonical_name': exp0['exported_canonical_name'],
            },
            'bound_export': None,
            'usage_notice': (
                f'Certified in {provider_theory} ({exp0["seal_id"]}); request_import before referencing '
                'as a theorem, or expand and adapt locally.'
            ),
        }

    return {
        'usage_mode': 'adapt_locally_only',
        'can_reference_theorem_directly': False,
        'import_option': None,
        'bound_export': None,
        'usage_notice': (
            f'Unsealed Local GREEN experience in {provider_theory} (cannot reference {provider_theory}.{artifact["name"]} '
            'directly); expand script and adapt/re-prove locally.'
        ),
    }
