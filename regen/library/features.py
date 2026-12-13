"""Tokenization, proposition signature extraction, Isar subgoal indexing, and structural ranking."""
import hashlib
import re

from regen.checker.proof_batches import _scrub_isabelle_text

OUTER_STOPWORDS = frozenset({
    'lemma', 'theorem', 'corollary', 'proposition', 'assumes', 'shows', 'fixes',
    'where', 'and', 'for', 'if', 'in', 'is', 'let', 'have', 'show', 'obtain',
    'from', 'with', 'then', 'thus', 'hence', 'using', 'unfolding', 'by', 'apply',
    'proof', 'qed', 'done', 'next', 'case', 'context', 'begin', 'end', 'trueprop',
    'prop', 'imp',
})

_ISAR_CLAUSE_RE = re.compile(
    r'(?m)^[ \t]*(?:then[ \t]+|thus[ \t]+|hence[ \t]+|from[^\n]*?[ \t]+)?'
    r'(have|show)[ \t]+'
    r'(?:([A-Za-z][A-Za-z0-9_\']*)[ \t]*:[ \t]*)?'
    r'(?:"([^"\n]{4,400})"|\\<open>([\s\S]{4,400}?)\\<close>)'
)


def extract_tokens(text: str) -> list[str]:
    """Extract normalized Isabelle identifiers and underscore subwords without stopwords."""
    if not isinstance(text, str) or not text:
        return []
    cleaned = re.sub(r'\\<([^>]+)>', r' \1 ', text)
    atoms = re.findall(r"[A-Za-z][A-Za-z0-9_']*", cleaned)
    out = []
    seen = set()
    for atom in atoms:
        low = atom.lower()
        parts = [low, *(p for p in low.split('_') if p)]
        for part in parts:
            if len(part) <= 1 or part in OUTER_STOPWORDS:
                continue
            if part not in seen:
                seen.add(part)
                out.append(part)
    return out


def encoded_fts_tokens(text: str) -> str:
    """Hex-encode tokens so primes and underscores are indexed losslessly by SQLite FTS5."""
    return ' '.join('t' + tok.encode('utf-8').hex() for tok in extract_tokens(text))


def collapse_preview(text: str, *, max_chars: int = 180) -> str:
    compact = re.sub(r'\s+', ' ', (text or '').strip())
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 3] + '...'


def syntax_signature(statement: str, context: list[str] | tuple[str, ...] = ()) -> dict:
    """Fallback structural fingerprint when Isabelle elaboration is unavailable (syntax_only)."""
    full_text = '\n'.join([*(context or ()), statement or ''])
    # Extract inner quoted propositions if present
    props = re.findall(r'"([^"]+)"', statement or '')
    core = props[-1] if props else (statement or '')
    # Split outer meta-implications or HOL implications
    imp_parts = re.split(r'\\<Longrightarrow>|==>|\\<longrightarrow>|-->', core)
    prem_count = max(0, len(imp_parts) - 1) + sum(
        1 for line in (context or ()) if 'assumes' in line
    )
    concl = imp_parts[-1].strip() if imp_parts else core.strip()
    if '=' in concl or '\\<equiv>' in concl:
        concl_head = 'HOL.eq'
    elif '\\<le>' in concl or '<=' in concl:
        concl_head = 'Orderings.ord_class.less_eq'
    elif '<' in concl:
        concl_head = 'Orderings.ord_class.less'
    elif '\\<in>' in concl:
        concl_head = 'Set.member'
    elif '\\<and>' in concl:
        concl_head = 'HOL.conj'
    else:
         toks = extract_tokens(concl)
         concl_head = toks[0] if toks else ''

    type_annots = re.findall(r'::\s*"?([A-Za-z0-9_.\'\s=>\\<>]+)"?', full_text)
    types = sorted(set(tok for annot in type_annots for tok in extract_tokens(annot)))
    consts = sorted(set(extract_tokens(core)))[:48]
    digest = 'syntax-sha1:' + hashlib.sha1(re.sub(r'\s+', ' ', core).encode('utf-8')).hexdigest()
    return {
        'feature_source': 'syntax_only',
        'prop_digest': digest,
        'concl_head': concl_head,
        'prem_count': prem_count,
        'consts': consts,
        'types': types[:32],
    }


def extract_isar_subgoals(proof_body: str, *, max_clauses: int = 24) -> list[dict]:
    """Deterministically extract explicit Isar `have` / `show` propositions outside comments."""
    if not isinstance(proof_body, str) or ('have' not in proof_body and 'show' not in proof_body):
        return []
    # Quick check that outer comments/strings are well-formed; ignore if malformed
    try:
        _ = _scrub_isabelle_text(proof_body)
    except ValueError:
        return []

    # Blank out (* ... *) comments while preserving exact line numbers and offsets!
    chars = list(proof_body)
    i, n, depth = 0, len(proof_body), 0
    quoted = False
    while i < n:
        if depth:
            if proof_body.startswith('(*', i):
                chars[i] = ' '; chars[i + 1] = ' '
                depth += 1; i += 2
            elif proof_body.startswith('*)', i):
                chars[i] = ' '; chars[i + 1] = ' '
                depth -= 1; i += 2
            else:
                if chars[i] != '\n':
                    chars[i] = ' '
                i += 1
        elif quoted:
            if proof_body[i] == '\\' and i + 1 < n:
                i += 2
            elif proof_body[i] == '"':
                quoted = False; i += 1
            else:
                i += 1
        elif proof_body.startswith('(*', i):
            chars[i] = ' '; chars[i + 1] = ' '
            depth = 1; i += 2
        elif proof_body[i] == '"':
            quoted = True; i += 1
        else:
            i += 1

    comment_free = ''.join(chars)
    clauses = []
    seen_props = set()
    for match in _ISAR_CLAUSE_RE.finditer(comment_free):
        kind = match.group(1)
        label = match.group(2) or ''
        prop = (match.group(3) or match.group(4) or '').strip()
        norm_prop = re.sub(r'\s+', ' ', prop)
        if not norm_prop or norm_prop.startswith('?') or norm_prop in seen_props:
            continue
        if len(extract_tokens(norm_prop)) == 0:
            continue
        seen_props.add(norm_prop)
        line_start = comment_free.count('\n', 0, match.start()) + 1
        line_end = comment_free.count('\n', 0, match.end()) + 1
        clauses.append({
            'clause_kind': kind,
            'label': label,
            'proposition': norm_prop,
            'statement': f'lemma {label or "isar_step"}: "{norm_prop}"',
            'line_start': line_start,
            'line_end': line_end,
        })
        if len(clauses) >= max_clauses:
            break
    return clauses


def _base_const_set(names) -> set[str]:
    out = set()
    for name in (names or ()):
        low = name.lower()
        out.add(low)
        base = low.rsplit('.', 1)[-1]
        if len(base) > 1 and base not in OUTER_STOPWORDS:
            out.add(base)
    return out


def structural_similarity(query_sig: dict, cand_sig: dict, *, lexical_score: float = 0.0) -> tuple[float, dict]:
    """Compute structural + typed similarity score and compact explanation."""
    score = float(lexical_score)
    reasons = []
    q_digest = query_sig.get('prop_digest') or ''
    c_digest = cand_sig.get('prop_digest') or ''
    if q_digest and c_digest and q_digest == c_digest:
        score += 5.0
        reasons.append('exact_prop_digest')

    q_head = (query_sig.get('concl_head') or '').lower()
    c_head = (cand_sig.get('concl_head') or '').lower()
    if q_head and c_head:
        if q_head == c_head or q_head.rsplit('.', 1)[-1] == c_head.rsplit('.', 1)[-1]:
            score += 1.25
            reasons.append(f'concl_head:{cand_sig.get("concl_head")}')

    q_consts = _base_const_set(query_sig.get('consts'))
    c_consts = _base_const_set(cand_sig.get('consts'))
    shared_consts = sorted(q_consts & c_consts)
    if q_consts and c_consts and shared_consts:
        jaccard = len(shared_consts) / max(1, len(q_consts | c_consts))
        coverage = len(shared_consts) / max(1, len(q_consts))
        score += 2.0 * jaccard + 1.0 * coverage

    q_types = _base_const_set(query_sig.get('types'))
    c_types = _base_const_set(cand_sig.get('types'))
    shared_types = sorted(q_types & c_types)
    if q_types and c_types and shared_types:
        type_jaccard = len(shared_types) / max(1, len(q_types | c_types))
        score += 0.6 * type_jaccard

    q_prems = query_sig.get('prem_count')
    c_prems = cand_sig.get('prem_count')
    if isinstance(q_prems, int) and isinstance(c_prems, int):
        score += 0.25 / (1.0 + abs(q_prems - c_prems))

    return round(score, 6), {
        'score': round(score, 4),
        'feature_source': cand_sig.get('feature_source', 'syntax_only'),
        'concl_head': cand_sig.get('concl_head') or '',
        'shared_consts': [c for c in shared_consts if '.' not in c][:5],
        'shared_types': [t for t in shared_types if '.' not in t][:4],
        'signals': reasons,
    }
