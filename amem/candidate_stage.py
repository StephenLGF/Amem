"""Preparatory facts are deliberately isolated from the formal fact/FTS tables."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from amem.redact import redact_text

AWAITING_EXAM = "awaiting_exam"
CURRENT_EXTRACTOR_VERSION = "v2-paragraph-tags"

SCHEMA = """
CREATE TABLE IF NOT EXISTS prepared_candidate (
    id TEXT PRIMARY KEY,
    origin TEXT NOT NULL,
    identity_key TEXT NOT NULL,
    source_path TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL DEFAULT '',
    project TEXT NOT NULL,
    summary TEXT NOT NULL,
    keywords TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'awaiting_exam',
    created_at TEXT NOT NULL,
    extractor_version TEXT NOT NULL DEFAULT ''
)
"""

# Created only by the explicit local publication entry point. The guard prevents
# the older conflict-decision API from turning an exam-bound proposal directly
# into a formal fact. It deliberately does not alter the direct extractor, whose
# source is still pending when it inserts its facts.
PUBLICATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS candidate_publication (
    candidate_id TEXT PRIMARY KEY,
    fact_id INTEGER NOT NULL,
    receipt_id INTEGER NOT NULL,
    source_path TEXT NOT NULL,
    project TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    source_fingerprint TEXT NOT NULL,
    rules_version TEXT NOT NULL,
    fact_sha256 TEXT NOT NULL,
    note_path TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('published','revoked')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS candidate_publication_active_fact
ON candidate_publication(fact_id) WHERE state='published';
CREATE TABLE IF NOT EXISTS candidate_publication_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id TEXT NOT NULL,
    fact_id INTEGER NOT NULL,
    receipt_id INTEGER NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('promoted','revoked')),
    reason TEXT NOT NULL,
    note_path TEXT NOT NULL,
    audit_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS candidate_publication_audit_candidate
ON candidate_publication_audit(candidate_id,id DESC);
CREATE TRIGGER IF NOT EXISTS prepared_candidate_exam_fact_guard
BEFORE INSERT ON fact
WHEN EXISTS (
    SELECT 1 FROM prepared_candidate AS c
    JOIN source AS s ON s.path=NEW.path
    WHERE c.origin='distill' AND c.source_path=NEW.path
      AND c.fingerprint=s.fingerprint AND c.project=s.project
      AND c.summary=NEW.summary AND c.status NOT IN ('promoted','admitted')
      AND s.state IN ('awaiting_exam','extracted')
)
BEGIN
    SELECT RAISE(ABORT, 'candidate_exam_required');
END;
"""


def ensure_schema(db: sqlite3.Connection) -> None:
    db.execute(SCHEMA)
    columns = {row[1] for row in db.execute("PRAGMA table_info(prepared_candidate)")}
    if "extractor_version" not in columns:
        db.execute("ALTER TABLE prepared_candidate ADD COLUMN extractor_version TEXT NOT NULL DEFAULT ''")
    db.execute(
        "CREATE INDEX IF NOT EXISTS prepared_source "
        "ON prepared_candidate(source_path,fingerprint,project,status)"
    )


def ensure_publication_schema(db: sqlite3.Connection) -> None:
    """Install controlled-publication state without changing normal staging."""
    ensure_schema(db)
    db.executescript(PUBLICATION_SCHEMA)


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(data) -> str:
    return hashlib.sha256(_json(data).encode("utf-8")).hexdigest()


def _safe(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _safe(v) for k, v in value.items()}
    return value


def stage_submission(repo: Path, normalized: dict) -> dict:
    """An inferred structured submission never writes a formal note."""
    from amem.knowledge import _index

    data = _safe({k: v for k, v in normalized.items() if k != "commit"})
    kind, project, key = data["kind"], data["project"], data["key"]
    summary, evidence = data["summary"], data["evidence"]
    identity = _digest(["submission", kind, project, key])
    # Different wording, evidence, or scope is a new version; no inheritance of a score.
    candidate_id = _digest(["submission", data])
    with _index(repo) as db:
        db.execute("BEGIN IMMEDIATE")
        ensure_schema(db)
        added = db.execute(
            """INSERT OR IGNORE INTO prepared_candidate
                (id,origin,identity_key,project,summary,keywords,evidence,payload,status,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (candidate_id, "submission", identity, project, summary, "", _json(evidence),
             _json(data), AWAITING_EXAM, datetime.now().astimezone().isoformat(timespec="seconds")),
        ).rowcount
        if added:
            db.execute(
                "UPDATE prepared_candidate SET status='superseded' "
                "WHERE origin='submission' AND identity_key=? AND id<>? AND status=?",
                (identity, candidate_id, AWAITING_EXAM),
            )
        current = db.execute("SELECT status FROM prepared_candidate WHERE id=?", (candidate_id,)).fetchone()[0]
    from amem.pipeline_log import record_event
    record_event(repo, "submit", agent=data.get("agent", ""), project=project, source=identity,
                 backend="manual", outcome="staged" if added else "no_new", count=int(bool(added)))
    if added:
        record_event(repo, "prepare", agent=data.get("agent", ""), project=project, source=identity,
                     backend="manual", outcome="staged", count=1)
    return {"stage": "prepared", "candidate_id": candidate_id, "submission_kind": kind,
            "submitted_key": key, "evidence": evidence, "exam_required": False,
            "formal_written": False, "candidate_status": current, "candidate_inserted": bool(added)}


def _merge_keywords(existing: str, incoming: str) -> str:
    merged: list[str] = []
    seen: set[str] = set()
    for token in (existing + " " + incoming).split():
        key = token.casefold()
        if key not in seen:
            seen.add(key)
            merged.append(token)
    return " ".join(merged)


def stage_extracted(db: sqlite3.Connection, row, fact: dict, *,
                    extractor_version: str = CURRENT_EXTRACTOR_VERSION) -> bool:
    """Called under the worker transaction; never indexes or publishes a model result."""
    p, fp, project = (row[key] for key in ("path", "fingerprint", "project"))
    summary, keywords, evidence = (_safe(fact.get(key, "")) for key in ("summary", "keywords", "evidence"))
    if not all(isinstance(v, str) for v in (summary, keywords, evidence)) or not summary.strip() or not evidence.strip():
        raise ValueError("候选需要非空结论和原文引文")
    ensure_schema(db)
    # Protect already promoted/certified candidates on the same verbatim evidence:
    # keep their promoted status and merge richer tags instead of overwriting.
    promoted = db.execute(
        """SELECT id, keywords FROM prepared_candidate
           WHERE origin='distill' AND source_path=? AND fingerprint=? AND project=?
             AND evidence=? AND status IN ('promoted','admitted') LIMIT 1""",
        (p, fp, project, evidence),
    ).fetchone()
    if promoted is not None:
        merged = _merge_keywords(promoted[1] or "", keywords)
        if merged != (promoted[1] or ""):
            db.execute(
                "UPDATE prepared_candidate SET keywords=?, extractor_version=? WHERE id=?",
                (merged, extractor_version, promoted[0]),
            )
        return False
    identity = _digest(["distill", p, fp, project, summary.casefold()])
    candidate_id = _digest(["distill", p, fp, project, summary, keywords, evidence])
    db.execute(
        """INSERT OR IGNORE INTO prepared_candidate
            (id,origin,identity_key,source_path,fingerprint,project,summary,keywords,evidence,status,created_at,extractor_version)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (candidate_id, "distill", identity, p, fp, project, summary, keywords, evidence,
         AWAITING_EXAM, datetime.now().astimezone().isoformat(timespec="seconds"), extractor_version),
    )
    db.execute(
        "UPDATE prepared_candidate SET extractor_version=? WHERE id=? AND status=?",
        (extractor_version, candidate_id, AWAITING_EXAM),
    )
    from amem.evolution import stage
    stage(db, candidate_id, row, fact)
    return db.execute("SELECT 1 FROM prepared_candidate WHERE id=? AND status=?",
                      (candidate_id, AWAITING_EXAM)).fetchone() is not None


def supersede_older_candidates(
    db: sqlite3.Connection, row, *,
    keep_ids: set[str] | None = None,
    extractor_version: str = CURRENT_EXTRACTOR_VERSION,
    single_chunk: bool = False,
) -> int:
    """Atomically retire superseded awaiting_exam candidates when a re-distill finishes."""
    ensure_schema(db)
    p, fp, project = (row[key] for key in ("path", "fingerprint", "project"))
    if single_chunk and keep_ids is not None:
        if keep_ids:
            marks = ",".join("?" for _ in keep_ids)
            return db.execute(
                f"""UPDATE prepared_candidate SET status='superseded'
                    WHERE origin='distill' AND source_path=? AND fingerprint=? AND project=?
                      AND status=? AND id NOT IN ({marks})""",
                (p, fp, project, AWAITING_EXAM, *sorted(keep_ids)),
            ).rowcount
        return 0
    return db.execute(
        """UPDATE prepared_candidate SET status='superseded'
           WHERE origin='distill' AND source_path=? AND fingerprint=? AND project=?
             AND status=? AND extractor_version<>?""",
        (p, fp, project, AWAITING_EXAM, extractor_version),
    ).rowcount


def has_prepared_source(db: sqlite3.Connection, row) -> bool:
    ensure_schema(db)
    return db.execute(
        "SELECT 1 FROM prepared_candidate WHERE source_path=? AND fingerprint=? AND project=? AND status=? LIMIT 1",
        (row["path"], row["fingerprint"], row["project"], AWAITING_EXAM),
    ).fetchone() is not None


def stage_legacy_note(*, kind: str, title: str, summary: str, memory_repo=None,
                      project=None, topic=None, section=None, before=None, workspace=None,
                      scope=None, agent=None, source=None, body=None, key=None, date=None,
                      commit=False) -> dict:
    """Compatibility commands use the same prep boundary for inferred notes."""
    from amem.store import project_slug, resolve_memory_repo

    if not title.strip() or not summary.strip():
        raise ValueError("候选标题和摘要不能为空")
    repo = resolve_memory_repo(memory_repo)
    project = project_slug(project or (topic.removeprefix("projects/") if topic else None) or workspace) or "general"
    evidence = [{"type": "file", "ref": str(source)}] if source else []
    return stage_submission(repo, {
        "kind": kind, "agent": agent or "legacy", "project": project,
        "key": key or _digest([project, kind, title]), "title": title, "summary": summary,
        "section": section, "scope": scope, "evidence": evidence,
        "before": before, "body": body, "date": date,
    })


def stage_promotion(note_ref: str, *, summary=None, topic=None, scope=None, memory_repo=None,
                    commit=False) -> dict:
    from amem.store import resolve_memory_repo

    repo = resolve_memory_repo(memory_repo).resolve()
    raw = note_ref.strip().strip("[]")
    ref = Path(raw)
    if not raw or ref.is_absolute() or any(part.startswith(".") for part in ref.parts):
        raise ValueError("必须提供记忆库内的笔记路径")
    candidates = [repo / raw, repo / (raw + ".md"), repo / "tasks" / (raw + ".md")]
    path = next((p.resolve() for p in candidates if p.is_file() and p.resolve().is_relative_to(repo)), None)
    if path is None:
        raise FileNotFoundError("未找到可提交考试的库内笔记")
    with path.open("rb") as f:
        snippet = f.read(4096).decode("utf-8", errors="replace").strip()
    return stage_legacy_note(kind="remember", title=path.stem, summary=summary or snippet,
                             topic=topic, scope=scope, agent="promote", source=path.relative_to(repo).as_posix(),
                             memory_repo=repo)
