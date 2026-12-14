"""Versioned, evidence-backed knowledge storage with conservative legacy sync.

All public write helpers use the caller's connection without committing or starting
an explicit transaction.  Evidence offsets are Unicode character offsets into the
stored, fingerprint-matching UTF-8 source; duplicate excerpts are never guessed.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Iterable, Iterator

__all__ = ["ensure", "sync", "publish", "documents", "decide"]

MAX_SOURCE_BYTES = 8 * 1024 * 1024
LEGACY_DIMENSION = "legacy"
LEGACY_VERSION = "legacy-v1"
LEGACY_BATCH = "legacy-sync-v1"

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS knowledge (
        knowledge_id TEXT PRIMARY KEY,
        project TEXT NOT NULL,
        origin TEXT NOT NULL,
        current_version_id TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS knowledge_version (
        id TEXT PRIMARY KEY,
        knowledge_id TEXT NOT NULL,
        project TEXT NOT NULL,
        summary TEXT NOT NULL,
        tags_json TEXT NOT NULL,
        dimension TEXT NOT NULL,
        version TEXT NOT NULL,
        rule_version TEXT NOT NULL,
        state TEXT NOT NULL,
        superseded_by TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(knowledge_id) REFERENCES knowledge(knowledge_id)
    )""",
    """CREATE INDEX IF NOT EXISTS knowledge_version_current
       ON knowledge_version(knowledge_id,state)""",
    """CREATE TABLE IF NOT EXISTS evidence (
        id TEXT PRIMARY KEY,
        path TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        quote TEXT NOT NULL,
        quote_hash TEXT NOT NULL,
        start_offset INTEGER NOT NULL,
        end_offset INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(path,fingerprint,quote_hash,start_offset,end_offset)
    )""",
    """CREATE TABLE IF NOT EXISTS knowledge_evidence (
        version_id TEXT NOT NULL,
        evidence_id TEXT NOT NULL,
        document_id TEXT NOT NULL UNIQUE,
        batch_id TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(version_id,evidence_id),
        FOREIGN KEY(version_id) REFERENCES knowledge_version(id),
        FOREIGN KEY(evidence_id) REFERENCES evidence(id)
    )""",
    """CREATE INDEX IF NOT EXISTS knowledge_evidence_source
       ON knowledge_evidence(evidence_id,version_id)""",
    """CREATE TABLE IF NOT EXISTS knowledge_batch (
        version_id TEXT NOT NULL,
        evidence_id TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(version_id,evidence_id,batch_id),
        FOREIGN KEY(version_id,evidence_id)
            REFERENCES knowledge_evidence(version_id,evidence_id)
    )""",
    """CREATE TABLE IF NOT EXISTS knowledge_conflict (
        case_id TEXT PRIMARY KEY,
        knowledge_id TEXT NOT NULL,
        prior_version_id TEXT NOT NULL,
        candidate_version_id TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'candidate',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        resolved_at TEXT,
        UNIQUE(prior_version_id,candidate_version_id),
        FOREIGN KEY(knowledge_id) REFERENCES knowledge(knowledge_id),
        FOREIGN KEY(prior_version_id) REFERENCES knowledge_version(id),
        FOREIGN KEY(candidate_version_id) REFERENCES knowledge_version(id)
    )""",
    """CREATE INDEX IF NOT EXISTS knowledge_conflict_pending
       ON knowledge_conflict(knowledge_id,state)""",
    """CREATE TABLE IF NOT EXISTS legacy_fact_state (
        fact_id INTEGER PRIMARY KEY,
        knowledge_id TEXT NOT NULL,
        version_id TEXT NOT NULL,
        state TEXT NOT NULL,
        observed_hash TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(knowledge_id) REFERENCES knowledge(knowledge_id),
        FOREIGN KEY(version_id) REFERENCES knowledge_version(id)
    )""",
    """CREATE INDEX IF NOT EXISTS legacy_fact_version
       ON legacy_fact_state(knowledge_id,version_id,state)""",
)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: object) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def ensure(db: sqlite3.Connection) -> None:
    """Create only missing second-phase objects, without altering legacy tables."""
    for statement in _SCHEMA:
        db.execute(statement)


def _text(value: object, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    result = value.strip()
    if not result or len(result) > max(0, maximum):
        raise ValueError(f"{field} 为空或超过 {maximum} 字符")
    return result


def _keywords(values: object) -> list[str]:
    if not isinstance(values, list) or len(values) > 16:
        raise ValueError("keywords 必须是最多 16 项的 list[str]")
    result = []
    for value in values:
        item = _text(value, "keyword", 60)
        if item not in result:
            result.append(item)
    return result


def _legacy_keywords(value: object) -> list[str] | None:
    if not isinstance(value, str):
        return None
    try:
        return _keywords(value.split())
    except ValueError:
        return None


def _version_id(knowledge_id: str, project: str, summary: str, tags: list[str],
                dimension: str, version: str) -> str:
    return "kv_" + _digest([
        "knowledge-version", knowledge_id, project, summary, tags, dimension, version,
    ])


def _existing_file(repo: Path, raw_path: object) -> tuple[str, Path]:
    root_alias = Path(os.path.abspath(str(Path(repo).expanduser())))
    root = root_alias.resolve(strict=True)
    if not root.is_dir() or not isinstance(raw_path, (str, os.PathLike)):
        raise ValueError("repo 必须是现有目录，path 必须是库内路径")
    raw = Path(raw_path).expanduser()
    if not str(raw) or any(part in {"", ".", ".."} for part in raw.parts):
        raise ValueError("path 不是明确的库内相对路径")
    if raw.is_absolute():
        absolute = Path(os.path.abspath(str(raw)))
        try:
            relative = absolute.relative_to(root_alias)
        except ValueError:
            # The caller may already have resolved a system-level root alias.
            relative = absolute.resolve(strict=True).relative_to(root)
        candidate = root / relative
    else:
        candidate = root / raw
    lexical = Path(os.path.abspath(str(candidate)))
    resolved = candidate.resolve(strict=True)
    if resolved != lexical or not resolved.is_file() or not resolved.is_relative_to(root):
        raise ValueError("path 必须指向库内普通文件，不能经过符号链接")
    relative = resolved.relative_to(root)
    if (relative.suffix != ".md" or any(part.startswith(".") for part in relative.parts)):
        raise ValueError("path 必须是非隐藏目录中的 Markdown 文件")
    return relative.as_posix(), resolved


def _read_source(repo: Path, raw_path: object, fingerprint: object) -> tuple[str, str] | None:
    if not isinstance(fingerprint, str) or len(fingerprint) != 64 or any(
            character not in "0123456789abcdef" for character in fingerprint):
        return None
    try:
        relative, path = _existing_file(repo, raw_path)
        with path.open("rb") as stream:
            data = stream.read(MAX_SOURCE_BYTES + 1)
        if len(data) > MAX_SOURCE_BYTES or hashlib.sha256(data).hexdigest() != fingerprint:
            return None
        return relative, data.decode("utf-8")
    except (OSError, RuntimeError, UnicodeError, ValueError):
        return None


def _locate(text: str, quote: object) -> tuple[str, int, int] | None:
    if not isinstance(quote, str):
        return None
    clean = quote.strip()
    if not clean or len(clean) > 900:
        return None
    start = text.find(clean)
    if start < 0 or text.find(clean, start + 1) >= 0:
        return None
    return clean, start, start + len(clean)


def _isolation_context(db: sqlite3.Connection, repo: Path) -> dict:
    from amem.knowledge import _evaluation_isolation_enabled, _evaluation_rules

    blocked = set()
    if _has_table(db, "manual_batch_disposition"):
        blocked.update((row["path"], row["fingerprint"]) for row in db.execute(
            "SELECT path,fingerprint FROM manual_batch_disposition "
            "WHERE applied_state='review_quarantined'"
        ))
    skipped = set()
    if _has_table(db, "evaluation_skip"):
        skipped.update((row["path"], row["fingerprint"]) for row in db.execute(
            "SELECT path,fingerprint FROM evaluation_skip"
        ))
    return {
        "rules": _evaluation_rules(repo) if _evaluation_isolation_enabled() else {},
        "quarantined": blocked,
        "evaluation_skips": skipped,
    }


def _isolated(repo: Path, path: str, fingerprint: str, context: dict) -> bool:
    from amem.knowledge import _is_working_material, _matched_evaluation_rule

    return bool(
        _is_working_material(path, repo)
        or (path, fingerprint) in context["quarantined"]
        or (path, fingerprint) in context["evaluation_skips"]
        or _matched_evaluation_rule(repo, path, context["rules"])
    )


def _verified_evidence(db: sqlite3.Connection, repo: Path, raw_path: object,
                       quote: object, context: dict | None = None) -> dict | None:
    """Return a current official source and unique quote, or None on any mismatch."""
    try:
        relative, _ = _existing_file(repo, raw_path)
        if not _has_table(db, "source"):
            return None
        source = db.execute(
            "SELECT path,fingerprint,project,state FROM source WHERE path=?", (relative,)
        ).fetchone()
        if (source is None or source["state"] != "extracted"
                or not isinstance(source["project"], str) or not source["project"].strip()):
            return None
        read = _read_source(repo, relative, source["fingerprint"])
        if read is None:
            return None
        _, text = read
        located = _locate(text, quote)
        if located is None:
            return None
        clean_quote, start, end = located
        context = context if context is not None else _isolation_context(db, repo)
        if _isolated(repo, relative, source["fingerprint"], context):
            return None
        quote_hash = hashlib.sha256(clean_quote.encode("utf-8")).hexdigest()
        return {
            "id": "e_" + _digest([
                "evidence", relative, source["fingerprint"], quote_hash, start, end,
            ]),
            "path": relative,
            "fingerprint": source["fingerprint"],
            "project": source["project"],
            "quote": clean_quote,
            "quote_hash": quote_hash,
            "start_offset": start,
            "end_offset": end,
        }
    except (OSError, RuntimeError, UnicodeError, ValueError, sqlite3.Error):
        return None


def _knowledge(db: sqlite3.Connection, knowledge_id: str, project: str,
               origin: str) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM knowledge WHERE knowledge_id=?", (knowledge_id,)
    ).fetchone()
    if row is None:
        db.execute(
            "INSERT INTO knowledge(knowledge_id,project,origin) VALUES(?,?,?)",
            (knowledge_id, project, origin),
        )
        row = db.execute(
            "SELECT * FROM knowledge WHERE knowledge_id=?", (knowledge_id,)
        ).fetchone()
    if row["origin"] != origin:
        raise ValueError("知识 ID 已属于其他同步来源")
    if row["project"] != project:
        if origin != "legacy":
            raise ValueError("知识 ID 已属于其他项目")
        # A fact keeps its numeric identity when its official source changes project.
        # The new project gets its own immutable version; the old one stays historical.
        db.execute(
            "UPDATE knowledge SET project=? WHERE knowledge_id=?", (project, knowledge_id)
        )
        row = db.execute(
            "SELECT * FROM knowledge WHERE knowledge_id=?", (knowledge_id,)
        ).fetchone()
    return row


def _attach(db: sqlite3.Connection, version_id: str, item: dict, batch_id: str) -> None:
    columns = ("id", "path", "fingerprint", "quote", "quote_hash", "start_offset", "end_offset")
    db.execute(
        "INSERT OR IGNORE INTO evidence(id,path,fingerprint,quote,quote_hash,start_offset,end_offset) "
        "VALUES(?,?,?,?,?,?,?)", tuple(item[key] for key in columns),
    )
    stored = db.execute("SELECT * FROM evidence WHERE id=?", (item["id"],)).fetchone()
    if stored is None or any(stored[key] != item[key] for key in columns):
        raise ValueError("证据 ID 与已存证据不一致")
    document_id = "d_" + _digest(["document", version_id, item["id"]])
    db.execute(
        "INSERT OR IGNORE INTO knowledge_evidence(version_id,evidence_id,document_id,batch_id) "
        "VALUES(?,?,?,?)", (version_id, item["id"], document_id, batch_id),
    )
    db.execute(
        "INSERT OR IGNORE INTO knowledge_batch(version_id,evidence_id,batch_id) VALUES(?,?,?)",
        (version_id, item["id"], batch_id),
    )


def _activate(db: sqlite3.Connection, knowledge_id: str, version_id: str) -> None:
    db.execute(
        "UPDATE knowledge_version SET state='superseded',superseded_by=? "
        "WHERE knowledge_id=? AND state='active' AND id<>?",
        (version_id, knowledge_id, version_id),
    )
    db.execute(
        "UPDATE knowledge_version SET state='active',superseded_by=NULL WHERE id=?",
        (version_id,),
    )
    db.execute(
        "UPDATE knowledge SET current_version_id=? WHERE knowledge_id=?",
        (version_id, knowledge_id),
    )


def publish(db: sqlite3.Connection, repo: Path, *, path: str | os.PathLike,
            summary: str, keywords: list[str], evidence: str, dimension: str,
            version: str, batch_id: str, knowledge_id: str | None = None) -> str:
    """Publish one verified excerpt and return its stable textual knowledge ID.

    A changed version under an existing ID is quarantined as a conflict candidate;
    adding evidence to an unchanged active/candidate version is idempotent.
    """
    ensure(db)
    repo = Path(repo)
    summary = _text(summary, "summary", 600)
    tags = _keywords(keywords)
    dimension = _text(dimension, "dimension", 120)
    version = _text(version, "version", 120)
    batch_id = _text(batch_id, "batch_id", 200)
    if not isinstance(evidence, str):
        raise ValueError("evidence 必须是摘录字符串")
    item = _verified_evidence(db, repo, path, evidence)
    if item is None:
        raise ValueError("来源不是当前正式文件、未通过隔离规则或摘录无法唯一定位")
    if knowledge_id is None:
        identity = " ".join(summary.split()).casefold()
        knowledge_id = "k_" + _digest([
            "knowledge", item["project"], identity, dimension,
        ])
    else:
        knowledge_id = _text(knowledge_id, "knowledge_id", 200)
    entity = _knowledge(db, knowledge_id, item["project"], "published")
    if entity["origin"] == "legacy":  # Kept explicit if callers use a legacy-looking ID.
        raise ValueError("旧事实同步知识不能通过 publish 改写")
    version_id = _version_id(
        knowledge_id, item["project"], summary, tags, dimension, version,
    )
    existing = db.execute(
        "SELECT * FROM knowledge_version WHERE id=?", (version_id,)
    ).fetchone()
    if existing is not None:
        expected = (knowledge_id, item["project"], summary, _json(tags), dimension, version)
        actual = tuple(existing[key] for key in (
            "knowledge_id", "project", "summary", "tags_json", "dimension", "version",
        ))
        if actual != expected:
            raise ValueError("知识版本 ID 与已存版本不一致")
        if existing["state"] in {"active", "candidate"}:
            _attach(db, version_id, item, batch_id)
        # Rejected and superseded versions stay retired on replay.
        return knowledge_id

    current = None
    if entity["current_version_id"]:
        current = db.execute(
            "SELECT * FROM knowledge_version WHERE id=? AND knowledge_id=?",
            (entity["current_version_id"], knowledge_id),
        ).fetchone()
        if current is None or current["state"] != "active":
            raise ValueError("知识当前版本无效，拒绝推断取代关系")
    state = "active" if current is None else "candidate"
    db.execute(
        """INSERT INTO knowledge_version
           (id,knowledge_id,project,summary,tags_json,dimension,version,rule_version,state)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (version_id, knowledge_id, item["project"], summary, _json(tags),
         dimension, version, version, state),
    )
    if current is None:
        db.execute(
            "UPDATE knowledge SET current_version_id=? WHERE knowledge_id=?",
            (version_id, knowledge_id),
        )
    else:
        case_id = "c_" + _digest([
            "conflict", knowledge_id, current["id"], version_id,
        ])
        db.execute(
            """INSERT OR IGNORE INTO knowledge_conflict
               (case_id,knowledge_id,prior_version_id,candidate_version_id)
               VALUES(?,?,?,?)""",
            (case_id, knowledge_id, current["id"], version_id),
        )
    _attach(db, version_id, item, batch_id)
    return knowledge_id


def decide(db: sqlite3.Connection, case_id: str, choice: str) -> str:
    """Apply an explicit human decision: old, new, or both; never call a model."""
    ensure(db)
    if choice not in {"old", "new", "both"}:
        raise ValueError("裁决必须是 old、new 或 both")
    case = db.execute(
        "SELECT * FROM knowledge_conflict WHERE case_id=?", (case_id,)
    ).fetchone()
    if case is None or case["state"] != "candidate":
        raise ValueError("冲突不存在或已经裁决")
    entity = db.execute(
        "SELECT * FROM knowledge WHERE knowledge_id=?", (case["knowledge_id"],)
    ).fetchone()
    prior = db.execute(
        "SELECT * FROM knowledge_version WHERE id=?", (case["prior_version_id"],)
    ).fetchone()
    candidate = db.execute(
        "SELECT * FROM knowledge_version WHERE id=?", (case["candidate_version_id"],)
    ).fetchone()
    if (entity is None or prior is None or candidate is None
            or entity["current_version_id"] != prior["id"]
            or prior["state"] != "active" or candidate["state"] != "candidate"):
        raise ValueError("冲突版本已失效，需重新同步后人工复核")
    if choice == "new":
        _activate(db, case["knowledge_id"], candidate["id"])
    elif choice == "both":
        db.execute(
            "UPDATE knowledge_version SET state='active',superseded_by=NULL WHERE id=?",
            (candidate["id"],),
        )
        db.execute(
            "UPDATE knowledge SET current_version_id=? WHERE knowledge_id=?",
            (candidate["id"], case["knowledge_id"]),
        )
    else:
        db.execute(
            "UPDATE knowledge_version SET state='rejected' WHERE id=?",
            (candidate["id"],),
        )
    db.execute(
        "UPDATE knowledge_conflict SET state=?,resolved_at=CURRENT_TIMESTAMP WHERE case_id=?",
        (choice, case_id),
    )
    return choice


def _observed_hash(row: sqlite3.Row) -> str:
    return _digest([
        "legacy-fact", row["id"], row["path"], row["summary"], row["keywords"],
        row["evidence"], row["fingerprint"], row["project"], row["state"],
    ])


def sync(db: sqlite3.Connection, repo: Path) -> dict:
    """Incrementally mirror current official legacy facts without model calls.

    Missing, edited, non-formal, stale, or newly isolated facts invalidate only
    their live mapping.  Historical versions, evidence, and links are retained.
    """
    ensure(db)
    repo = Path(repo)
    context = _isolation_context(db, repo)
    rows = []
    if _has_table(db, "fact") and _has_table(db, "source"):
        rows = db.execute(
            """SELECT f.id,f.path,f.summary,f.keywords,f.evidence,
                      s.fingerprint,s.project,s.state
               FROM fact f LEFT JOIN source s ON s.path=f.path ORDER BY f.id"""
        ).fetchall()
    current_ids = {row["id"] for row in rows}
    previous = {
        row["fact_id"]: row for row in db.execute("SELECT * FROM legacy_fact_state")
    }
    deleted = 0
    for fact_id, state in previous.items():
        if fact_id not in current_ids and state["state"] != "deleted":
            db.execute(
                "UPDATE legacy_fact_state SET state='deleted',updated_at=CURRENT_TIMESTAMP "
                "WHERE fact_id=?", (fact_id,),
            )
        deleted += int(fact_id not in current_ids)
    active = invalid = 0
    for row in rows:
        fact_id = row["id"]
        observed = _observed_hash(row)
        tags = _legacy_keywords(row["keywords"])
        item = None
        if (tags is not None and isinstance(row["summary"], str) and row["summary"].strip()
                and len(row["summary"].strip()) <= 600):
            item = _verified_evidence(db, repo, row["path"], row["evidence"], context)
        if item is None:
            invalid += 1
            if fact_id in previous:
                db.execute(
                    "UPDATE legacy_fact_state SET state='invalid',observed_hash=?,"
                    "updated_at=CURRENT_TIMESTAMP WHERE fact_id=?",
                    (observed, fact_id),
                )
            continue
        summary = row["summary"].strip()
        knowledge_id = "legacy_" + _digest(["legacy-fact-id", fact_id])
        entity = _knowledge(db, knowledge_id, item["project"], "legacy")
        version_id = _version_id(
            knowledge_id, item["project"], summary, tags, LEGACY_DIMENSION, LEGACY_VERSION,
        )
        saved = db.execute(
            "SELECT * FROM knowledge_version WHERE id=?", (version_id,)
        ).fetchone()
        old_state = previous.get(fact_id)
        unchanged = bool(
            saved is not None and saved["state"] == "active"
            and entity["current_version_id"] == version_id
            and old_state is not None and old_state["state"] == "active"
            and old_state["version_id"] == version_id
            and old_state["observed_hash"] == observed
            and db.execute(
                "SELECT 1 FROM knowledge_evidence WHERE version_id=? AND evidence_id=?",
                (version_id, item["id"]),
            ).fetchone()
        )
        if not unchanged:
            if saved is None:
                db.execute(
                    """INSERT INTO knowledge_version
                       (id,knowledge_id,project,summary,tags_json,dimension,version,rule_version,state)
                       VALUES(?,?,?,?,?,?,?,?, 'candidate')""",
                    (version_id, knowledge_id, item["project"], summary, _json(tags),
                     LEGACY_DIMENSION, LEGACY_VERSION, LEGACY_VERSION),
                )
            _activate(db, knowledge_id, version_id)
            _attach(db, version_id, item, LEGACY_BATCH)
            db.execute(
                """INSERT INTO legacy_fact_state
                   (fact_id,knowledge_id,version_id,state,observed_hash)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(fact_id) DO UPDATE SET knowledge_id=excluded.knowledge_id,
                       version_id=excluded.version_id,state=excluded.state,
                       observed_hash=excluded.observed_hash,updated_at=CURRENT_TIMESTAMP""",
                (fact_id, knowledge_id, version_id, "active", observed),
            )
        active += 1
    return {"active": active, "invalid": invalid, "deleted": deleted}


def documents(db: sqlite3.Connection, repo: Path, *, document_ids: Iterable[str] | None = None,
              project: str = "") -> Iterator[dict]:
    """Yield one current verified document for every active knowledge/evidence link."""
    repo = Path(repo)
    required = {"knowledge", "knowledge_version", "evidence", "knowledge_evidence", "source"}
    if any(not _has_table(db, name) for name in required):
        return
    fact_columns = "NULL,NULL,NULL,NULL,NULL"
    fact_join = ""
    if _has_table(db, "fact"):
        fact_columns = "f.path,f.summary,f.keywords,f.evidence,f.id"
        fact_join = "LEFT JOIN fact f ON f.id=l.fact_id"
    clauses = ["v.state='active'"]
    parameters: list[str] = []
    if project:
        clauses.append("v.project=?")
        parameters.append(project)
    if document_ids is not None:
        ids = tuple(dict.fromkeys(document_ids))
        if not ids:
            return
        if len(ids) > 100 or any(not isinstance(item, str) or not item or len(item) > 256 for item in ids):
            raise ValueError("invalid evidence document ID batch")
        clauses.append("d.document_id IN (" + ",".join("?" for _ in ids) + ")")
        parameters.extend(ids)
    rows = db.execute(
        f"""SELECT d.document_id,e.path,e.fingerprint,e.quote,e.quote_hash,
                   e.start_offset,e.end_offset,v.id AS version_id,v.project,
                   v.summary,v.tags_json,v.dimension,v.version,k.knowledge_id,
                   k.origin,k.current_version_id,l.fact_id,l.state AS legacy_state,
                   {fact_columns}
            FROM knowledge_evidence d
            JOIN knowledge_version v ON v.id=d.version_id
            JOIN knowledge k ON k.knowledge_id=v.knowledge_id
            JOIN evidence e ON e.id=d.evidence_id
            JOIN source s ON s.path=e.path AND s.fingerprint=e.fingerprint
                         AND s.project=v.project AND s.state='extracted'
            LEFT JOIN legacy_fact_state l ON l.version_id=v.id
                                      AND l.knowledge_id=k.knowledge_id
            {fact_join}
            WHERE {" AND ".join(clauses)}
            ORDER BY k.knowledge_id,v.id,e.path,e.start_offset,e.id""",
        parameters,
    ).fetchall()
    if not rows:
        return
    context = _isolation_context(db, repo)
    files: dict[tuple[str, str], str | None] = {}
    offset = len(fact_columns.split(","))
    for row in rows:
        values = tuple(row)
        base = values[:-offset]
        (document_id, path, fingerprint, quote, quote_hash, start, end,
         version_id, project, summary, tags_json, dimension, version,
         knowledge_id, origin, current_version_id, legacy_fact_id, legacy_state) = base
        fact_path, fact_summary, fact_keywords, fact_quote, fact_id = values[-offset:]
        if not all(isinstance(value, str) and value for value in (
                document_id, path, fingerprint, quote, quote_hash, version_id,
                project, summary, dimension, version, knowledge_id, origin)):
            continue
        if origin not in {"published", "legacy"}:
            continue
        try:
            tags = json.loads(tags_json)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            continue
        if origin == "legacy":
            if (current_version_id != version_id or legacy_state != "active"
                    or legacy_fact_id is None or fact_id != legacy_fact_id
                    or fact_path != path or fact_summary != summary
                    or fact_quote != quote or _legacy_keywords(fact_keywords) != tags):
                continue
        if _isolated(repo, path, fingerprint, context):
            continue
        key = (path, fingerprint)
        if key not in files:
            read = _read_source(repo, path, fingerprint)
            files[key] = read[1] if read is not None else None
        text = files[key]
        if text is None:
            continue
        located = _locate(text, quote)
        if (located is None or located[0] != quote
                or type(start) is not int or type(end) is not int
                or (start, end) != (located[1], located[2])
                or hashlib.sha256(quote.encode("utf-8")).hexdigest() != quote_hash):
            continue
        yield {
            "id": document_id,
            "path": path,
            "project": project,
            "summary": summary,
            "tags": tags,
            "quote": quote,
            "dimension": dimension,
            "version": version,
            "fingerprint": fingerprint,
            "start": start,
            "end": end,
            "knowledge_id": knowledge_id,
        }
