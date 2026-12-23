"""Durable extraction queue, keyword index, and evidence-grounded knowledge notes."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

from amem.daily_summary import summarize_daily
from amem.llm import ModelError, complete_json, model_configured
from amem.redact import redact_text
from amem.pipeline_log import TZ as TZ_SHANGHAI
from amem.store import DAILY_LEARNING, DAILY_READING, atomic_write_text, project_slug, search_memory

STATE_SQL = """
CREATE TABLE IF NOT EXISTS source (
    path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, project TEXT NOT NULL,
    source_day TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
    next_offset INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS distill_completion (
    source_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    lane TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (source_id, fingerprint, lane)
);
CREATE TABLE IF NOT EXISTS maintenance_history (
    day TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS retry_cooldown (
    path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, retry_after REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS failure_queue_1 (
    path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
    error TEXT NOT NULL DEFAULT '', queued_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS failure_queue_2 (
    path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
    error TEXT NOT NULL DEFAULT '', queued_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fact (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL, summary TEXT NOT NULL,
    keywords TEXT NOT NULL, evidence TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS fact_source ON fact(path);
CREATE TABLE IF NOT EXISTS evaluation_skip (
    path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, project TEXT NOT NULL,
    reason TEXT NOT NULL, rule TEXT NOT NULL, skipped_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retrieval_hint (
    project TEXT NOT NULL, alias TEXT NOT NULL, query TEXT NOT NULL,
    scope TEXT NOT NULL, source TEXT NOT NULL,
    PRIMARY KEY (project, alias)
);
"""

FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS fact_fts USING fts5(
    summary, keywords, tokenize='trigram', content='fact', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS fact_insert AFTER INSERT ON fact BEGIN
    INSERT INTO fact_fts(rowid,summary,keywords) VALUES(new.id,new.summary,new.keywords);
END;
CREATE TRIGGER IF NOT EXISTS fact_update AFTER UPDATE OF summary,keywords ON fact BEGIN
    INSERT INTO fact_fts(fact_fts,rowid,summary,keywords) VALUES('delete',old.id,old.summary,old.keywords);
    INSERT INTO fact_fts(rowid,summary,keywords) VALUES(new.id,new.summary,new.keywords);
END;
CREATE TRIGGER IF NOT EXISTS fact_delete AFTER DELETE ON fact BEGIN
    INSERT INTO fact_fts(fact_fts,rowid,summary,keywords) VALUES('delete',old.id,old.summary,old.keywords);
END;
"""


def _optional_conflicts():
    """Return the optional consistency extension without breaking core memory."""
    try:
        return importlib.import_module("amem.conflicts")
    except ModuleNotFoundError as exc:
        if exc.name != "amem.conflicts":
            raise
        return None


@contextmanager
def _index(repo: Path):
    directory = repo / ".amem"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not (directory / ".gitignore").exists():
        atomic_write_text(directory / ".gitignore", "*\n")
    connection = sqlite3.connect(directory / "knowledge.sqlite3", timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        conflicts = _optional_conflicts()
        queue_tables = {"failure_queue_1", "failure_queue_2"}
        existing_tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('failure_queue_1','failure_queue_2')"
        )}
        connection.executescript(STATE_SQL + (conflicts.SCHEMA if conflicts else ""))
        if not queue_tables.issubset(existing_tables):
            timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
            for attempts, table in ((1, "failure_queue_1"), (2, "failure_queue_2")):
                connection.execute(
                    f"""INSERT OR IGNORE INTO {table}(path,fingerprint,error,queued_at)
                        SELECT path,fingerprint,'',? FROM source WHERE state='pending' AND attempts=?""",
                    (timestamp, attempts),
                )
            connection.execute("UPDATE source SET state='failed' WHERE state='pending' AND attempts>=3")
            connection.commit()
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(source)")}
        if ("source_day" not in columns or "next_offset" not in columns
                or "distilled_version" not in columns or "redistill_requested" not in columns):
            connection.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(source)")}
            if "source_day" not in columns:
                connection.execute("ALTER TABLE source ADD COLUMN source_day TEXT NOT NULL DEFAULT ''")
                paths = connection.execute("SELECT path FROM source").fetchall()
                connection.executemany("UPDATE source SET source_day=? WHERE path=?", [
                    (_source_day(repo, row["path"]), row["path"]) for row in paths
                ])
            if "next_offset" not in columns:
                connection.execute("ALTER TABLE source ADD COLUMN next_offset INTEGER NOT NULL DEFAULT 0")
            if "distilled_version" not in columns:
                connection.execute("ALTER TABLE source ADD COLUMN distilled_version TEXT NOT NULL DEFAULT ''")
            if "redistill_requested" not in columns:
                connection.execute("ALTER TABLE source ADD COLUMN redistill_requested INTEGER NOT NULL DEFAULT 0")
            connection.commit()
        indexed = connection.execute("SELECT 1 FROM sqlite_master WHERE name='fact_fts'").fetchone()
        try:
            connection.executescript(FTS_SQL)
            if not indexed:
                connection.execute("INSERT INTO fact_fts(fact_fts) VALUES('rebuild')")
        except sqlite3.OperationalError as exc:
            if "no such tokenizer" not in str(exc) and "no such module" not in str(exc):
                raise
        connection.commit()
        yield connection
        connection.commit()
    finally:
        connection.close()


@contextmanager
def _read_index(repo: Path):
    database = (repo / ".amem" / "knowledge.sqlite3").resolve()
    connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


_FAILURE_QUEUE_TABLES = ("failure_queue_1", "failure_queue_2")


def _clear_failure_queues(db: sqlite3.Connection, path: str) -> None:
    for table in _FAILURE_QUEUE_TABLES:
        db.execute(f"DELETE FROM {table} WHERE path=?", (path,))


def _record_source_failure(db: sqlite3.Connection, row: sqlite3.Row, error: BaseException) -> tuple[int, str]:
    """Move one source through failure queues 1/2, then retain it as failed."""
    current = db.execute(
        "SELECT attempts,state FROM source WHERE path=? AND fingerprint=?",
        (row["path"], row["fingerprint"]),
    ).fetchone()
    if not current or current["state"] != "pending":
        return (current["attempts"], current["state"]) if current else (0, "missing")
    attempts = current["attempts"] + 1
    _clear_failure_queues(db, row["path"])
    state = "failed" if attempts >= 3 else "pending"
    db.execute(
        "UPDATE source SET attempts=?,state=? WHERE path=? AND fingerprint=?",
        (attempts, state, row["path"], row["fingerprint"]),
    )
    if state == "failed":
        db.execute("INSERT OR REPLACE INTO retry_cooldown VALUES(?,?,?)",
                   (row["path"], row["fingerprint"], datetime.now().timestamp() + 86400))
    if state == "pending":
        table = _FAILURE_QUEUE_TABLES[attempts - 1]
        db.execute(
            f"INSERT INTO {table}(path,fingerprint,error,queued_at) VALUES(?,?,?,?)",
            (row["path"], row["fingerprint"], redact_text(str(error))[:1000],
             datetime.now().astimezone().isoformat(timespec="seconds")),
        )
    return attempts, state


def _note_identity(path: str) -> str:
    match = re.fullmatch(r"(history/[^/]+)/\d{4}-\d{2}-\d{2}-(.+)\.md", path)
    return f"{match[1]}/{match[2]}" if match else path


_EVALUATION_ISOLATION_ENV = "AMEM_EVALUATION_ISOLATION"
_EVALUATION_DATASETS_ENV = "AMEM_EVALUATION_DATASETS"
_EVALUATION_EXCLUDED_SOURCES_ENV = "AMEM_EVALUATION_EXCLUDED_SOURCES"
_DEFAULT_EVALUATION_PRODUCTS = (
    "amem/self_exam.py",
    "evals/retrieval_queries.json",
    "evals/retrieval_baseline.json",
    "evals/self-exam.json",
    "evals/self-exam-check.json",
)


def _evaluation_isolation_enabled() -> bool:
    value = os.environ.get(_EVALUATION_ISOLATION_ENV, "1").strip().casefold()
    return value not in {"0", "false", "no", "off"}


def _add_evaluation_rule(rules: dict[str, str], repo: Path, raw: object, reason: str) -> None:
    if not isinstance(raw, str) or not raw.strip():
        return
    value = raw.strip().replace("\\", "/")
    candidate = Path(value).expanduser()
    if candidate.is_absolute():
        try:
            value = candidate.resolve().relative_to(repo.resolve()).as_posix()
        except (OSError, ValueError):
            return
    else:
        while value.startswith("./"):
            value = value[2:]
    if not value or value.startswith("/") or ".." in Path(value).parts:
        return
    # Longest rules are checked first. Adding a second reason for the same path
    # is unnecessary and would make the audit result dependent on JSON ordering.
    rules.setdefault(value, reason)


def _evaluation_rules(repo: Path) -> dict[str, str]:
    """Build extraction rules exclusively from declared evaluation artifacts.

    Query expectations are deliberately not read here: expected_sources and
    forbidden_sources belong to self-exam scoring, never to distillation.
    """
    rules: dict[str, str] = {}
    for source in _DEFAULT_EVALUATION_PRODUCTS:
        _add_evaluation_rule(rules, repo, source, "evaluation_artifact")
    _add_evaluation_rule(
        rules, repo,
        Path.home() / "Library" / "Application Support" / "amem" / "self-exam.json",
        "evaluation_artifact",
    )

    configured = os.environ.get(_EVALUATION_DATASETS_ENV)
    dataset_values = configured.split(os.pathsep) if configured is not None else [
        str(Path(__file__).resolve().parents[1] / "evals" / "retrieval_queries.json")
    ]
    for raw_dataset in dataset_values:
        if not raw_dataset.strip():
            continue
        dataset = Path(raw_dataset).expanduser().resolve()
        _add_evaluation_rule(rules, repo, dataset, "evaluation_artifact")
        # A custom in-Vault dataset keeps its neighbouring baseline/reports isolated too.
        for name in ("retrieval_baseline.json", "self-exam.json", "self-exam-check.json"):
            _add_evaluation_rule(rules, repo, dataset.with_name(name), "evaluation_artifact")
        try:
            payload = json.loads(dataset.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        artifacts = payload.get("evaluation_artifacts", [])
        if isinstance(artifacts, list):
            for source in artifacts:
                _add_evaluation_rule(rules, repo, source, "evaluation_artifact")

    extra = os.environ.get(_EVALUATION_EXCLUDED_SOURCES_ENV, "")
    for source in extra.split(os.pathsep):
        _add_evaluation_rule(rules, repo, source, "configured_exclusion")
    return rules


def _matched_evaluation_rule(repo: Path, source: str, rules: dict[str, str]) -> tuple[str, str] | None:
    normalized = source.replace("\\", "/").rstrip("/")
    for prefix, reason in sorted(rules.items(), key=lambda item: len(item[0]), reverse=True):
        boundary = prefix.rstrip("/")
        if normalized == boundary or normalized.startswith(boundary + "/"):
            return reason, prefix
    return None


def _sync_evaluation_sources(repo: Path, *, ingested_only=False) -> tuple[list[dict], list[str]]:
    """Apply current artifact rules and reconcile only this guard's audit rows."""
    repo = Path(repo)
    enabled = _evaluation_isolation_enabled()
    rules = _evaluation_rules(repo) if enabled else {}
    scope = _INGEST_PATH_SQL if ingested_only else "1"
    skipped = []
    restored = []
    with _index(repo) as db:
        db.execute("BEGIN IMMEDIATE")
        audits = db.execute(
            f"""SELECT evaluation_skip.*,source.state,source.fingerprint AS current_fingerprint
               FROM evaluation_skip JOIN source USING(path) WHERE {scope}"""
        ).fetchall()
        for row in audits:
            if row["state"] != "skipped" or row["fingerprint"] != row["current_fingerprint"]:
                continue
            match = _matched_evaluation_rule(repo, row["path"], rules) if enabled else None
            if match is None:
                changed = db.execute(
                    "UPDATE source SET state='pending' WHERE path=? AND fingerprint=? AND state='skipped'",
                    (row["path"], row["fingerprint"]),
                ).rowcount
                if changed:
                    db.execute(
                        "DELETE FROM evaluation_skip WHERE path=? AND fingerprint=?",
                        (row["path"], row["fingerprint"]),
                    )
                    restored.append(row["path"])
            elif (row["reason"], row["rule"]) != match:
                reason, rule = match
                db.execute(
                    "UPDATE evaluation_skip SET reason=?,rule=? WHERE path=? AND fingerprint=?",
                    (reason, rule, row["path"], row["fingerprint"]),
                )

        rows = db.execute(f"SELECT * FROM source WHERE state='pending' AND {scope}").fetchall()
        matches = [(row, _matched_evaluation_rule(repo, row["path"], rules)) for row in rows]
        matches = [(row, match) for row, match in matches if match is not None]
        tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        for row, match in matches:
            reason, rule = match
            changed = db.execute(
                "UPDATE source SET state='skipped' WHERE path=? AND fingerprint=? AND state='pending'",
                (row["path"], row["fingerprint"]),
            ).rowcount
            if not changed:
                continue
            db.execute(
                """INSERT INTO evaluation_skip(path,fingerprint,project,reason,rule,skipped_at)
                   VALUES(?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET
                       fingerprint=excluded.fingerprint,project=excluded.project,
                       reason=excluded.reason,rule=excluded.rule,skipped_at=excluded.skipped_at""",
                (row["path"], row["fingerprint"], row["project"], reason, rule, timestamp),
            )
            for table in ("backlog_retry", "backlog_claim"):
                if table in tables:
                    db.execute(f"DELETE FROM {table} WHERE path=?", (row["path"],))
            skipped.append({"source": row["path"], "project": row["project"],
                            "reason": reason, "rule": rule})
    return skipped, restored


def isolate_evaluation_sources(repo: Path) -> list[dict]:
    """Skip only evaluation products and restore obsolete guard decisions.

    Disabling the guard restores only still-skipped, fingerprint-matching rows
    recorded in evaluation_skip. Every enabled call also recomputes old skips.
    """
    skipped, _ = _sync_evaluation_sources(repo)
    return skipped


def recompute_evaluation_isolation(repo: Path) -> dict:
    """Public repair entry point for historical false skips."""
    skipped, restored = _sync_evaluation_sources(repo)
    return {"skipped": skipped, "restored": restored}


def _source_day(repo: Path, relative: str) -> str:
    dated = re.match(r"history/[^/]+/(\d{4}-\d{2}-\d{2})-", relative)
    if dated:
        return dated[1]
    compact = re.match(r"tasks/(?:tb-|artifacts/pl-)(\d{4})(\d{2})(\d{2})-", relative)
    if compact:
        return "-".join(compact.groups())
    try:
        return datetime.fromtimestamp((repo / relative).stat().st_mtime).date().isoformat()
    except FileNotFoundError:
        return ""


def queue_sources(
    repo: Path, paths: list[tuple[Path, str] | tuple[Path, str, str]],
) -> int:
    rows = []
    for path, project, *day in paths:
        if not path.is_file():
            continue
        relative = path.resolve().relative_to(repo.resolve()).as_posix()
        fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
        source_day = day[0] if day else _source_day(repo, relative)
        rows.append((relative, fingerprint, project, source_day))
    if not rows:
        return 0
    with _index(repo) as db:
        db.execute("BEGIN IMMEDIATE")
        registered = {_note_identity(row[0]): row[0] for row in db.execute("SELECT path FROM source ORDER BY path")}
        current = {}
        for row in sorted(rows):
            current[_note_identity(row[0])] = row
        accepted = []
        for identity, row in current.items():
            previous = registered.get(identity)
            if previous and previous > row[0]:
                continue
            if previous and previous != row[0]:
                db.execute("DELETE FROM fact WHERE path=?", (previous,))
                db.execute("DELETE FROM evaluation_skip WHERE path=?", (previous,))
                db.execute("DELETE FROM source WHERE path=?", (previous,))
                _clear_failure_queues(db, previous)
            if previous == row[0]:
                existing = db.execute(
                    "SELECT fingerprint,project FROM source WHERE path=?", (row[0],),
                ).fetchone()
                if existing and (existing["fingerprint"] != row[1] or existing["project"] != row[2]):
                    _clear_failure_queues(db, row[0])
                db.execute("""DELETE FROM fact WHERE path=? AND EXISTS (
                    SELECT 1 FROM source WHERE path=? AND project<>?)""", (row[0], row[0], row[2]))
            accepted.append(row)
        result = db.executemany("""
            INSERT INTO source(path,fingerprint,project,source_day) VALUES(?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET fingerprint=excluded.fingerprint,
                project=excluded.project,source_day=excluded.source_day,
                state=CASE WHEN source.fingerprint<>excluded.fingerprint OR source.project<>excluded.project
                           THEN 'pending' ELSE source.state END,
                attempts=CASE WHEN source.fingerprint<>excluded.fingerprint OR source.project<>excluded.project
                               THEN 0 ELSE source.attempts END,
                next_offset=CASE WHEN source.fingerprint<>excluded.fingerprint OR source.project<>excluded.project
                                 THEN 0 ELSE source.next_offset END
            WHERE source.fingerprint<>excluded.fingerprint OR source.project<>excluded.project
                OR source.source_day<>excluded.source_day
        """, accepted)
        return result.rowcount


def ingest_session(repo, agent, project, key, title, summary, refs):
    """Queue a stable, redacted high-priority session without writing a fact."""
    slug = hashlib.sha256(json.dumps([agent, project, key]).encode()).hexdigest()[:24]
    output = repo / "sessions" / "inputs" / f"high-{slug}.md"
    note = f"# {title}\n\n{summary}\n\n来源：{agent} · {'、'.join(refs)}\n"
    atomic_write_text(output, redact_text(note))
    count = queue_sources(repo, [(output, project_slug(project))])
    from amem.pipeline_log import record_event
    record_event(repo, "ingest", agent=agent, project=project_slug(project),
                 source=output.relative_to(repo).as_posix(), source_day=_source_day(repo, output.relative_to(repo).as_posix()),
                 outcome="pending" if count else "no_new", count=count)
    return str(output)


def _valid_ingest_day(value: str) -> bool:
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _ingest_file(path: Path, project: str, repo: Path, *, source_day: str = "") -> dict:
    path = path.expanduser().resolve(strict=True)
    original = path.read_text(encoding="utf-8")
    if not original.strip():
        raise ValueError("输入文件为空")
    safe_text = redact_text(original)
    slug = hashlib.sha256(str(path).encode()).hexdigest()[:16]
    output = repo / "sessions" / "inputs" / f"{slug}.md"
    atomic_write_text(output, f"# {redact_text(path.name)}\n\n{safe_text.rstrip()}\n")
    relative = output.relative_to(repo).as_posix()
    day = source_day or datetime.now(TZ_SHANGHAI).date().isoformat()
    changed = queue_sources(repo, [(output, project_slug(project), day)])
    from amem.source_id import source_id
    return {"path": str(output), "state": "pending" if changed else "unchanged",
            "source_day": day, "source_id": source_id(repo, relative),
            "fingerprint": hashlib.sha256(output.read_bytes()).hexdigest()}


def resolve_daily_ingest(repo: Path, identifier: str, fingerprint: str) -> dict:
    from amem.source_id import source_id
    import stat

    if not re.fullmatch(r"src_[a-f0-9]{64}", identifier) or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
        raise ValueError("需要有效的 ingest source_id 和 fingerprint")
    try:
        with _read_index(repo) as db:
            matches = [r for r in db.execute(
                f"SELECT path, fingerprint, source_day, project FROM source WHERE {_INGEST_PATH_SQL}"
            ) if source_id(repo, r["path"]) == identifier]
    except sqlite3.Error as exc:
        raise ValueError("找不到已接收的 ingest 记录") from exc
    if len(matches) != 1 or matches[0]["fingerprint"] != fingerprint:
        raise ValueError("找不到匹配的 ingest 版本")
    row = dict(matches[0]); path = repo / row["path"]
    if path.is_symlink() or path.resolve().parent != (repo.resolve() / "sessions/inputs"):
        raise ValueError("原文路径无效")
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("原文文件无效")
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(65536), b""):
                digest.update(block)
    except OSError as exc:
        raise ValueError("无法核验已接收的原文") from exc
    if digest.hexdigest() != fingerprint:
        raise ValueError("已接收原文版本已改变")
    return row



def ingest_file(path: Path, project: str, repo: Path, *, agent: str = "", source_day: str = "") -> dict:
    from amem.pipeline_log import record_event

    try:
        if source_day and (not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", source_day)
                           or not _valid_ingest_day(source_day)):
            raise ValueError("--source-day 必须是有效的 YYYY-MM-DD 日期")
        result = _ingest_file(path, project, repo, source_day=source_day)
    except (OSError, UnicodeError, ValueError):
        record_event(repo, "ingest", agent=agent, project=project_slug(project), outcome="error")
        raise
    relative = Path(result["path"]).relative_to(repo).as_posix()
    record_event(repo, "ingest", agent=agent, project=project_slug(project),
                 source=relative, source_day=result["source_day"],
                 outcome="pending" if result["state"] == "pending" else "no_new", count=1)
    return result


def status(repo: Path) -> dict:
    with _index(repo) as db:
        counts = dict(db.execute("SELECT state, COUNT(*) FROM source GROUP BY state"))
        failure_queues = [db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                          for table in _FAILURE_QUEUE_TABLES]
    return {"pending": counts.get("pending", 0), "ready": counts.get("extracted", 0),
            "awaiting_exam": counts.get("awaiting_exam", 0), "failed": counts.get("failed", 0),
            "failure_queue_1": failure_queues[0], "failure_queue_2": failure_queues[1]}


def ingested_pending(repo: Path) -> int:
    if not (repo / ".amem" / "knowledge.sqlite3").is_file():
        return 0
    with _read_index(repo) as db:
        try:
            return db.execute(f"SELECT count(*) FROM source WHERE state='pending' AND {_INGEST_PATH_SQL}").fetchone()[0]
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            return 0


def maintenance_pending(repo: Path, since: str) -> tuple[int, int]:
    with _index(repo) as db:
        daily, historical = db.execute("""
            SELECT count(CASE WHEN source_day>=? THEN 1 END), count(CASE WHEN source_day<? THEN 1 END)
            FROM source WHERE state='pending'
        """, (since, since)).fetchone()
    return daily, historical


def claim_daily_history_attempt(repo: Path, day: str) -> bool:
    with _index(repo) as db:
        return db.execute("INSERT OR IGNORE INTO maintenance_history(day) VALUES(?)", (day,)).rowcount == 1


def pending_source_page(repo: Path, *, project: str = "", source_day: str = "",
                        limit: int = 20, offset: int = 0, pending_only: bool = True) -> dict:
    """Read registered sources and per-source completed runs without changing either."""
    from amem.source_id import source_id
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit 必须在 1–100 之间")
    if type(offset) is not int or not 0 <= offset <= 2**63 - 1:
        raise ValueError("offset 必须是非负整数")
    result = {"total": 0, "source_total": 0, "pending": 0, "count": 0,
              "limit": limit, "offset": offset, "pending_only": pending_only,
              "has_more": False, "sources": []}
    if not (repo / ".amem" / "knowledge.sqlite3").is_file():
        return result
    clauses = []
    parameters = []
    if project:
        clauses.append("project=?")
        parameters.append(project)
    if source_day:
        clauses.append("source_day=?")
        parameters.append(source_day)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    if pending_only:
        window = " WHERE " + " AND ".join([*clauses, "state='pending'"])
    else:
        window = where
    with _read_index(repo) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source'").fetchone():
            return result
        total, pending = db.execute(
            "SELECT COUNT(*), COUNT(CASE WHEN state='pending' THEN 1 END) FROM source"+where, parameters,
        ).fetchone()
        rows = db.execute(
            "SELECT path,project,source_day,state,attempts,next_offset FROM source"+window
            + " ORDER BY source_day DESC,path LIMIT ? OFFSET ?",
            (*parameters, limit, offset),
        ).fetchall()
        items = [dict(row, source_id=source_id(repo, row["path"])) for row in rows]
        counts = {}
        ids = list(dict.fromkeys(row["source_id"] for row in items if row["source_id"]))
        if ids and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='distill_completion'").fetchone():
            slots = ",".join("?" for _ in ids)
            counts = dict(db.execute(
                f"SELECT source_id,COUNT(*) FROM distill_completion WHERE source_id IN ({slots}) GROUP BY source_id",
                ids,
            ))
    for item in items:
        item["distill_count"] = counts.get(item["source_id"], 0)
        item["count_note"] = "verified_receipts_only"
    matching = pending if pending_only else total
    return {**result, "total": matching, "source_total": total, "pending": pending,
            "count": len(items), "has_more": offset + len(items) < matching, "sources": items}


def queue_status(repo: Path, project: str, limit: int) -> dict:
    from amem.source_id import source_id

    with _index(repo) as db:
        counts = dict(db.execute("SELECT state, COUNT(*) FROM source WHERE (?='' OR project=?) GROUP BY state", (project, project)))
        failure_queues = [
            db.execute(
                f"""SELECT COUNT(*) FROM {table} q JOIN source s
                    ON s.path=q.path AND s.fingerprint=q.fingerprint
                    WHERE (?='' OR s.project=?)""",
                (project, project),
            ).fetchone()[0]
            for table in _FAILURE_QUEUE_TABLES
        ]
        rows = db.execute(
            """SELECT s.path,s.project,s.state,s.attempts,
                      CASE WHEN EXISTS(SELECT 1 FROM failure_queue_1 q
                                       WHERE q.path=s.path AND q.fingerprint=s.fingerprint) THEN 1
                           WHEN EXISTS(SELECT 1 FROM failure_queue_2 q
                                       WHERE q.path=s.path AND q.fingerprint=s.fingerprint) THEN 2
                           ELSE 0 END AS failure_queue
               FROM source s WHERE (?='' OR s.project=?)
               ORDER BY CASE failure_queue WHEN 1 THEN 0 WHEN 2 THEN 1 ELSE 2 END,
                        (s.state='pending') DESC,s.rowid DESC LIMIT ?""",
            (project, project, limit),
        )
        sources = [dict(row) for row in rows]
        audit = {
            row["path"]: row for row in db.execute(
                "SELECT path,reason,rule FROM evaluation_skip"
            )
        }
        for item in sources:
            item["source_id"] = source_id(repo, item["path"])
            record = audit.get(item["path"]) if item["state"] == "skipped" else None
            if record is not None:
                item.update(reason=record["reason"], rule=record["rule"])
        return {"pending": counts.get("pending", 0), "ready": counts.get("extracted", 0),
                "awaiting_exam": counts.get("awaiting_exam", 0),
                "failed": counts.get("failed", 0),
                "failure_queue_1": failure_queues[0], "failure_queue_2": failure_queues[1],
                "sources": sources}


def find_knowledge(repo: Path, keywords: str, project: str, limit: int, *, read_only: bool = False) -> list[dict]:
    tokens = keywords.casefold().split()[:12]
    if not tokens:
        return []
    index = _read_index if read_only else _index
    with index(repo) as db:
        searchable = "fact.keywords || ' ' || fact.summary"
        predicates = ["source.state='extracted'", "(?='' OR source.project=?)"]
        arguments: list = [project, project]
        indexed = db.execute("SELECT 1 FROM sqlite_master WHERE name='fact_fts'").fetchone()
        index_terms = [term for term in tokens if len(term) >= 3]
        if indexed and index_terms:
            predicates.append("fact.id IN (SELECT rowid FROM fact_fts WHERE fact_fts MATCH ?)")
            arguments.append(" AND ".join('"' + token.replace('"', '""') + '"' for token in index_terms))
        for token in tokens:
            predicates.append(f"instr(lower({searchable}), ?) > 0")
            arguments.append(token)
        rows = db.execute(
            "SELECT fact.*, source.project FROM fact JOIN source USING(path) WHERE "
            + " AND ".join(predicates) + " ORDER BY fact.id DESC LIMIT ?",
            (*arguments, limit),
        )
        return [dict(row) for row in rows]


# Compatibility facade: keep every moved public/private name importable here.
from amem.queue_repo import (
    INGEST_PATH_SQL, ingest_path_sql, pending_source_sql, PENDING_SOURCE_SQL,
    live_queue_counts, requeue_sources, select_pending_sources, select_backlog_sources,
)
_INGEST_PATH_SQL = INGEST_PATH_SQL

from amem.distill_engine import (
    CHUNK_SIZE, CHUNKS_PER_ROUND, _CHUNK_SIZE_ENV, _CHUNKS_PER_ROUND_ENV,
    _positive_environment_int, _configured_chunk_size, _configured_chunk_budget, _chunks,
    _SUMMARY_EVIDENCE_OVERLAP_ENV, _SUMMARY_EVIDENCE_DEFAULT_OVERLAP, _NATURAL_LANGUAGE_MIN_CJK, _NATURAL_LANGUAGE_MIN_CJK_RATIO,
    _CJK_RUN, _NUMBER_OR_DATE, _ENGLISH_TOKEN, _ENGLISH_PROSE_TOKENS,
    _PATH_ANCHOR, _COMMAND_OPTION_ANCHOR, _ENGLISH_DIRECTION, _CHINESE_DIRECTION_ENGLISH,
    _ENGLISH_DIRECTION_CHINESE, _STRUCTURED_FIELD_SUMMARIES, _STRUCTURED_OR_COMMAND_EVIDENCE, _STRUCTURED_ALLOWED_VALUE,
    _ONLY_ALLOWED, _ONLY_VALUES, _EVIDENCE_BILINGUAL_TERMS, _CHINESE_DIRECTION_PAIRS,
    _ENGLISH_DIRECTION_PAIRS, _SUMMARY_EVIDENCE_MESSAGES, _SummaryEvidenceError, _summary_overlap_threshold,
    _cjk_characters, _cjk_bigrams, _is_english_direction_token, _cjk_overlap_applicable,
    _structured_summary_supported, _structured_legacy_qualifier_tokens, _canonical_english_token, _canonical_english_tokens,
    _supported_evidence_bigrams, _technical_anchors, _technical_paraphrase_supported, _low_natural_language_summary_supported,
    _normalized_supported_only_allow, _summary_technical_anchors, _direction_anchor_supported, _has_literal_mismatch,
    _summary_evidence_diagnostics, _CHINESE_NEGATION_ADVERBS, _CHINESE_NEGATION_PATTERN, _chinese_polarity,
    _english_polarity, _paired_direction_polarity, _DIRECTION_SUBJECT_ASPECT, _DIRECTION_SUBJECT_PUNCTUATION,
    _DIRECTION_SUBJECT_TRAILING_MODIFIER, _normalized_direction_subject, _same_direction_subject, _has_paired_direction_mismatch,
    _SUPPORTED_DIRECTION_ENUM, _has_only_allow_scope_mismatch, _support_direction_occurrences, _success_outcome_occurrences,
    _has_scoped_polarity_mismatch, _equivalent_direction_predicate_supported, _has_direction_mismatch, _validate_summary_evidence,
    _extract_chunk, _ExtractedFacts, _extract, _publish_mode,
    _record_distill_completion, _commit_source_chunk, _fact_projection_path, _fact_projection_text,
    _render_facts, _retire_fact_projection, _source_results, _incremental_source_results,
    distill,
)

from amem.qa import (
    _daily_question_date, _vault_note, _daily_evidence, SOURCE_WEIGHTS,
    _DEFAULT_SOURCE_WEIGHT, SOURCE_TIERS, WORKING_MATERIAL_SOURCES, _is_working_material,
    _source_weight, _source_prefix, _source_tier, rank_with_source_weights,
    search_memory_with_source_weights, _search_evidence, _evidence_from_rows, _SEARCH_INSTRUCTION,
    _retrieve, _load_hints, _save_hints, _INSUFFICIENT_ANSWER,
    _GAP_ONLY_FOLLOWUP, _is_pure_insufficiency, _model_answer, _prepared_answer,
    _fallback_answer, answer,
)
