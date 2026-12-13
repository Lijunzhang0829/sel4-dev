"""Paged definition candidates and high-selectivity navigation token extraction."""
import re
import sqlite3

ISABELLE_KEYWORDS = frozenset({
    'lemma', 'theorem', 'corollary', 'proposition', 'fixes', 'assumes', 'shows',
    'obtains', 'where', 'and', 'if', 'then', 'else', 'let', 'in', 'case', 'of',
    'context', 'begin', 'end', 'interpretation', 'for', 'True', 'False', 'Some',
    'None', 'fst', 'snd', 'nat', 'int', 'bool', 'list', 'set', 'option', 'simp',
    'wp', 'intro', 'elim', 'dest',
})

BOILERPLATE_TOKENS = frozenset({
    'corres', 'corres_underlying', 'hoare_triple', 'valid', 'invs', "invs'",
    'no_fail', 'empty_fail', 'Arch',
})


def _literal_like(value):
    return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def definition_ids(database, terms, limit, offset):
    clauses = ["(canonical_name LIKE ? ESCAPE '\\' OR declaration_name LIKE ? ESCAPE '\\')"] * len(terms)
    params = [x for term in terms for x in ('%' + _literal_like(term) + '%',) * 2]
    equation = "(canonical_name LIKE '%\\_def%' ESCAPE '\\' OR canonical_name LIKE '%.simps%' OR canonical_name LIKE '%.equations%')"
    with sqlite3.connect(f'file:{database}?mode=ro', uri=True) as db:
        rows = db.execute(
            'SELECT record_id FROM premises WHERE (' + ' OR '.join(clauses)
            + ') AND ' + equation + ' ORDER BY canonical_name, record_id LIMIT ? OFFSET ?',
            [*params, limit + 1, offset],
        ).fetchall()
    return [r[0] for r in rows[:limit]], offset + limit if len(rows) > limit else None


def mentioned_identifiers(record):
    text = re.sub(r'\\<[^>]+>', ' ', record['exact_statement'])
    return sorted(set(re.findall(r"[A-Za-z][A-Za-z0-9_'.]*", text)))


def known_definition_stems(database):
    """Extract recognized definition/constant stems from v2 parent-premises.sqlite."""
    if database is None:
        return set()
    stems = set()
    with sqlite3.connect(f'file:{database}?mode=ro', uri=True) as db:
        rows = db.execute(
            "SELECT canonical_name, declaration_name FROM premises "
            "WHERE canonical_name LIKE '%\\_def%' ESCAPE '\\' "
            "OR canonical_name LIKE '%.simps%' OR canonical_name LIKE '%.equations%'"
        ).fetchall()
    for canonical, declaration in rows:
        for raw in (canonical, declaration):
            base = raw.rsplit('.', 1)[-1]
            for suffix in ('_def', '_simps', '.simps', '.equations'):
                if base.endswith(suffix):
                    base = base[:-len(suffix)]
            if len(base) > 2 and base not in ISABELLE_KEYWORDS:
                stems.add(base)
    return stems


def extract_navigation_identifiers(contract, *, recognized_stems=None, doc_freq=None,
                                   total_contracts=1, max_tokens=8):
    """Select compact, informative navigation identifiers for a catalog card.

    Prioritizes explicit definition_refs and stems recognized in the frozen
    premise database while downweighting keywords, short bound variables, and
    boilerplate wrappers—without a rigid 50% cutoff that could erase the main
    shared operation in small catalogs.
    """
    recognized_stems = recognized_stems or set()
    doc_freq = doc_freq or {}
    own_name = contract.get('name', '')
    priority = []
    for ref in contract.get('definition_refs', ()) or ():
        stem = str(ref).rsplit('.', 1)[-1]
        if stem.endswith('_def') and len(stem) > 4:
            stem = stem[:-4]
        if stem and stem not in ISABELLE_KEYWORDS and stem not in priority:
            priority.append(stem)

    text = re.sub(r'\\<[^>]+>', ' ', contract.get('exact_statement', ''))
    raw_tokens = []
    for tok in re.findall(r"[A-Za-z][A-Za-z0-9_']*", text):
        if tok == own_name or tok in ISABELLE_KEYWORDS or len(tok) <= 2:
            continue
        if tok not in raw_tokens:
            raw_tokens.append(tok)

    def rank_key(tok):
        in_refs = 0 if tok in priority else 1
        in_db = 0 if tok in recognized_stems else 1
        is_boiler = 1 if tok in BOILERPLATE_TOKENS else 0
        freq = doc_freq.get(tok, 1)
        # Prefer tokens shared by >=2 contracts (useful for grouping) over singletons,
        # while downweighting tokens present in every single contract of large catalogs.
        near_universal = 1 if (total_contracts >= 20 and freq >= total_contracts * 0.92) else 0
        shared_bonus = 0 if freq >= 2 else 1
        return (is_boiler, near_universal, in_refs, in_db, shared_bonus, freq, tok)

    candidates = list(dict.fromkeys([*priority, *raw_tokens]))
    candidates.sort(key=rank_key)
    return candidates[:max_tokens]
