"""Read-only projection of the default Isabelle Arch context, never proof evidence."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

SCHEMA = "foundation-schema-v1"
ROOT = Path(__file__).resolve().parent / "state/foundation"
PLAIN = re.compile(r"[\w']+(?:\.[\w']+)*")


def build(tsv, db, environment):
    """Build a new snapshot. Only the launcher can activate a completed file."""
    with db.open("xb"):
        pass
    try:
        with closing(sqlite3.connect(db)) as con:
            con.executescript("""
                CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE entries(id INTEGER PRIMARY KEY,kind TEXT,canonical TEXT,body TEXT,tail TEXT);
                CREATE TABLE aliases(name TEXT,kind TEXT,entry INTEGER,PRIMARY KEY(name,kind)) WITHOUT ROWID;
                CREATE INDEX suffix ON entries(tail,kind);
                CREATE INDEX spellings ON aliases(entry);
            """)
            with tsv.open(encoding="utf-8") as source:
                for i, line in enumerate(source, 1):
                    if line == "PM_EXPORT_DONE\n":
                        if i == 1 or source.read(1):
                            raise ValueError("Invalid export boundary")
                        break
                    kind, name, aliases, body = line.rstrip("\n").split("\t")
                    if kind not in ("fact", "constant", "abbreviation") or not name or not aliases.strip():
                        raise ValueError(f"Invalid binding at line {i}")
                    con.execute("INSERT INTO entries VALUES (?,?,?,?,?)",
                                (i, kind, name, body, name.rsplit(".", 1)[-1]))
                    con.executemany("INSERT INTO aliases VALUES (?,?,?)",
                                    ((a, kind, i) for a in aliases.split()))
                else:
                    raise ValueError("Incomplete Isabelle export")
            # The host preparing a seed and its consumer need not have the same
            # optional SQLite extensions. Use a portable, deduplicated token index.
            con.execute("CREATE TABLE terms(word TEXT,entry INTEGER,weight INTEGER,"
                        "PRIMARY KEY(word,entry)) WITHOUT ROWID")
            for i, name, body in con.execute("SELECT id,canonical,body FROM entries"):
                title = tokens(name)
                con.executemany("INSERT INTO terms VALUES (?,?,?)",
                                ((k, i, 4 if k in title else 1) for k in sorted(title | tokens(body))))
            con.executemany("INSERT INTO metadata VALUES (?,?)",
                            (("schema", SCHEMA), ("environment", environment)))
            con.commit()
    except BaseException:
        db.unlink(missing_ok=True)
        raise


def tokens(text):
    return set(re.findall("[a-z0-9]{2,}", text.lower())) - {
        "longrightarrow", "rightarrow", "and", "lambda", "equiv", "lbrakk", "rbrakk"}


def connect(db, environment):
    con = sqlite3.connect(db.resolve(strict=True).as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        meta = dict(con.execute("SELECT key,value FROM metadata"))
        if meta.get("schema") != SCHEMA or meta.get("environment") != environment:
            raise ValueError("Incompatible foundation snapshot")
        con.row_factory = sqlite3.Row
        return con
    except BaseException:
        con.close()
        raise


def active(root=ROOT):
    """Launcher checks the digest once before admission. Never silently open an old DB."""
    marker = root / "active.json"
    if not marker.exists():
        return None, None
    meta = json.loads(marker.read_bytes())
    db = root / "base.sqlite"
    if db.is_symlink() or db.stat().st_size != meta["size"]:
        raise ValueError("Invalid foundation file, rebuild this projection")
    return connect(db, meta["environment"]), meta["environment"]


def resolve(db, name, kind="fact"):
    row = db.execute("""SELECT e.* FROM aliases a JOIN entries e ON a.entry=e.id
                        WHERE a.name=? AND a.kind=?""", (name, kind)).fetchone()
    return dict(row) if row is not None else None


def hit(row, version, *, name=None, score=0):
    return dict(id="Base_" + str(row["id"]), origin="base", backend="index",
                version=version, state="indexed", scope="arch", kind=row["kind"],
                name=name or row["canonical"], canonical=row["canonical"],
                preview=row["body"][:500], truncated=len(row["body"]) > 500, score=score)


def namespace_alternatives(db, name):
    """One exported spelling per possible binding in the frozen Arch context."""
    if "." not in name or resolve(db, name):
        return []
    tail = name.rsplit(".", 1)[-1]
    # Keep the owner of generated theorem families. The suffix "simps" alone
    # would match hundreds of unrelated definitions.
    suffix = tail
    if tail in {"simps", "cases", "defs", "induct", "intros", "elims", "update_convs"}:
        suffix = ".".join(name.split(".")[-2:])
    # Canonical names are labels and need not themselves resolve. Only return
    # spellings that the exporter checked against the exact same binding.
    rows = db.execute("""
        SELECT (SELECT a.name FROM aliases a
                WHERE a.entry=e.id AND a.kind='fact'
                ORDER BY length(a.name), a.name LIMIT 1) AS spelling
        FROM entries e WHERE e.tail=? AND e.kind='fact'
          AND (e.canonical=? OR substr(e.canonical,-length(?)-1)='.'||?)
        ORDER BY length(spelling), spelling LIMIT 6""", (tail, suffix, suffix, suffix))
    return [alias for alias, in rows if alias]


def hints(db, name):
    """Names to investigate, never assert they solve the original obligation."""
    stem = re.sub(r"(?:_def|\.simps)$", "", name)
    symbol = resolve(db, stem, "abbreviation") or resolve(db, stem, "constant")
    options = [stem + ext for ext in (".simps", "_def", "_defs", ".cases", ".intros", "_real_def")]
    valid = [n for n in options if n != name and resolve(db, n)]
    rows = db.execute("""SELECT e.canonical FROM entries e JOIN aliases a ON a.entry=e.id
                         WHERE e.tail=? AND e.kind='fact' AND a.name=e.canonical
                         ORDER BY length(e.canonical), e.canonical LIMIT 12""",
                      (name.rsplit(".", 1)[-1],))
    valid.extend(n for n, in rows if n.endswith("." + name))
    result = dict(symbol_kind=symbol["kind"] if symbol else None,
                  symbol=symbol["canonical"] if symbol else None,
                  alternatives=list(dict.fromkeys(valid))[:6])
    namespaces = namespace_alternatives(db, name)
    if namespaces:
        result.update(namespace_alternatives=namespaces, namespace_ambiguous=len(namespaces)>1)
    return result


def search(db, version, text, limit):
    """Rank exact aliases before weighted lexical matches inside the base only."""
    hits = []
    for kind in ("fact", "constant", "abbreviation"):
        row = resolve(db, text.strip(), kind)
        if row:
            hits.append(dict(hit(row, version, name=text.strip()), exact=True))
    words = sorted(tokens(text), key=lambda x: (-len(x), x))[:12]
    if words and len(hits) < limit:
        sql = """SELECT e.*, r.score FROM (
                  SELECT entry, SUM(weight) score FROM terms
                  WHERE word IN (%s) GROUP BY entry
                  ORDER BY score DESC, entry LIMIT ?
                 ) r JOIN entries e ON e.id=r.entry
                 ORDER BY r.score DESC, e.id""" % ",".join("?" for _ in words)
        seen = {h["id"] for h in hits}
        for row in db.execute(sql, [*words, limit + len(seen)]):
            h = hit(row, version, score=row["score"])
            if h["id"] not in seen:
                hits.append(h)
    return hits[:limit]
