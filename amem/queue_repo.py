"""Shared predicates and read/write helpers for the durable source queue."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

INGEST_PATH_SQL = "(path GLOB 'sessions/inputs/*.md' AND path NOT GLOB 'sessions/inputs/*/*')"


def ingest_path_sql(alias: str = "") -> str:
    """Return the staged-ingest path predicate, optionally table-qualified."""
    if not alias:
        return INGEST_PATH_SQL
    return f"({alias}.path GLOB 'sessions/inputs/*.md' AND {alias}.path NOT GLOB 'sessions/inputs/*/*')"


def pending_source_sql(alias: str = "") -> str:
    """Return the blue-green pending/redistill source predicate."""
    prefix = f"{alias}." if alias else ""
    return f"({prefix}state='pending' OR {prefix}redistill_requested=1)"


PENDING_SOURCE_SQL = pending_source_sql()


def live_queue_counts(repo: Path) -> tuple[int | None, int | None, int | None]:
    """Read live daily/historical/awaiting-exam counts without creating the index."""
    database = repo / ".amem" / "knowledge.sqlite3"
    if not database.is_file():
        return None, None, None
    try:
        # A URI is required so mode=ro cannot create a missing database.
        uri = database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            cols = {r[1] for r in connection.execute("PRAGMA table_info(source)")}
            queued = pending_source_sql() if "redistill_requested" in cols else "state='pending'"
            row = connection.execute(
                f"""
                SELECT count(CASE WHEN {queued} AND {INGEST_PATH_SQL} THEN 1 END),
                       count(CASE WHEN {queued} AND NOT {INGEST_PATH_SQL} THEN 1 END),
                       count(CASE WHEN state='awaiting_exam' THEN 1 END)
                FROM source
                """
            ).fetchone()
        return (int(row[0]), int(row[1]), int(row[2])) if row is not None else (None, None, None)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        # Old, partial, corrupt, or unreadable indexes have no live counts.
        return None, None, None


def requeue_sources(
    repo: Path, *, since: str = "", project: str = "", source_path: str = "",
    outdated_only: bool = False,
) -> dict:
    """Safely re-queue sources for re-distillation without wiping searchable data."""
    from amem import knowledge as _k
    from amem.candidate_stage import CURRENT_EXTRACTOR_VERSION

    if since:
        since = date.fromisoformat(since).isoformat()
    clauses = ["state IN ('awaiting_exam','extracted','failed')"]
    params: list[object] = []
    if since:
        clauses.append("source_day>=?")
        params.append(since)
    if project:
        clauses.append("project=?")
        params.append(project)
    if source_path:
        clauses.append("path=?")
        params.append(source_path)
    if outdated_only:
        clauses.append("distilled_version<>?")
        params.append(CURRENT_EXTRACTOR_VERSION)
    where = " AND ".join(clauses)
    with _k._index(repo) as db:
        db.execute("BEGIN IMMEDIATE")
        paths = [row[0] for row in db.execute(f"SELECT path FROM source WHERE {where}", params)]
        requeued = 0
        if paths:
            # Keep extracted/awaiting_exam states intact for zero-downtime blue-green re-distill;
            # only failed sources transition back to pending.
            requeued = db.execute(
                f"""UPDATE source
                    SET state=CASE WHEN state='failed' THEN 'pending' ELSE state END,
                        redistill_requested=CASE WHEN state IN ('awaiting_exam','extracted') THEN 1 ELSE 0 END,
                        attempts=0, next_offset=0
                    WHERE {where}""",
                params,
            ).rowcount
            for i in range(0, len(paths), 200):
                chunk = paths[i:i + 200]
                marks = ",".join("?" for _ in chunk)
                db.execute(f"DELETE FROM retry_cooldown WHERE path IN ({marks})", chunk)
    return {
        "requeued": requeued,
        "extractor_version": CURRENT_EXTRACTOR_VERSION,
        "since": since,
        "project": project,
        "source_path": source_path,
        "outdated_only": outdated_only,
    }


def select_pending_sources(
    db: sqlite3.Connection, *, project: str = "", since: str = "", before: str = "",
    source_path: str = "", expected_fingerprint: str = "", limit: int | None = 3,
    oldest: bool = False, ingested_only: bool = False,
) -> list[sqlite3.Row]:
    """Select the next pending/redistill sources in the established priority order."""
    scope = INGEST_PATH_SQL if ingested_only else "1"
    order = "ASC" if oldest else "DESC"
    return db.execute(
        f"""SELECT * FROM source WHERE {pending_source_sql()} AND attempts<3 AND (?='' OR project=?)
            AND source_day>=? AND (?='' OR source_day<?) AND (?='' OR path=?)
            AND (?='' OR fingerprint=?) AND {scope}
            ORDER BY (path GLOB 'sessions/inputs/high-*.md' AND attempts<2) DESC,
                     (state='pending' AND path GLOB 'sessions/inputs/*.md' AND path NOT GLOB 'sessions/inputs/*/*' AND distilled_version='') DESC,
                     CASE WHEN EXISTS(SELECT 1 FROM failure_queue_1 q WHERE q.path=source.path AND q.fingerprint=source.fingerprint) THEN 0
                          WHEN EXISTS(SELECT 1 FROM failure_queue_2 q WHERE q.path=source.path AND q.fingerprint=source.fingerprint) THEN 1
                          ELSE 2 END,
                     (state='pending') DESC,
                     (path GLOB 'sessions/inputs/*.md' AND path NOT GLOB 'sessions/inputs/*/*') DESC,
                     rowid {order} LIMIT ?""",
        (project, project, since, before, before, source_path, source_path,
         expected_fingerprint, expected_fingerprint, -1 if limit is None else limit),
    ).fetchall()


def select_backlog_sources(
    db: sqlite3.Connection, *, before: str, max_attempts: int, retry_after: float,
    lease_started_before: float, limit: int,
) -> list[sqlite3.Row]:
    """Select backlog rows that are neither cooling down nor under a live lease."""
    return db.execute(
        f"""SELECT s.* FROM source AS s
           LEFT JOIN backlog_retry AS r ON r.path=s.path AND r.fingerprint=s.fingerprint
           LEFT JOIN backlog_claim AS c ON c.path=s.path AND c.fingerprint=s.fingerprint
           WHERE {pending_source_sql('s')} AND s.source_day<? AND s.attempts<?
             AND (s.redistill_requested=1 OR NOT EXISTS (SELECT 1 FROM fact f WHERE f.path=s.path))
             AND NOT {ingest_path_sql('s')}
             AND (r.path IS NULL OR r.retry_after<=?)
             AND (c.path IS NULL OR c.claimed_at<=?)
           ORDER BY CASE WHEN EXISTS(SELECT 1 FROM failure_queue_1 q WHERE q.path=s.path AND q.fingerprint=s.fingerprint) THEN 0
                          WHEN EXISTS(SELECT 1 FROM failure_queue_2 q WHERE q.path=s.path AND q.fingerprint=s.fingerprint) THEN 1
                          ELSE 2 END,(s.state='pending') DESC,s.rowid ASC LIMIT ?""",
        (before, max_attempts, retry_after, lease_started_before, limit),
    ).fetchall()


__all__ = [
    "INGEST_PATH_SQL", "PENDING_SOURCE_SQL", "ingest_path_sql", "live_queue_counts",
    "pending_source_sql", "requeue_sources", "select_backlog_sources", "select_pending_sources",
]
