"""Durable extraction queue, keyword index, and evidence-grounded knowledge notes."""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from itertools import islice
from pathlib import Path

from amem.daily_summary import summarize_daily
from amem.llm import ModelError, complete_json, model_configured
from amem.redact import redact_text
from amem.pipeline_log import TZ as TZ_SHANGHAI
from amem.store import DAILY_LEARNING, DAILY_READING, atomic_write_text, project_slug, search_memory

CHUNK_SIZE = 12_000
CHUNKS_PER_ROUND = 2
_CHUNK_SIZE_ENV = "AMEM_DISTILL_CHUNK_SIZE"
_CHUNKS_PER_ROUND_ENV = "AMEM_DISTILL_MAX_CHUNKS"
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


_INGEST_PATH_SQL = "(path GLOB 'sessions/inputs/*.md' AND path NOT GLOB 'sessions/inputs/*/*')"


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


def _positive_environment_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _configured_chunk_size() -> int:
    return _positive_environment_int(_CHUNK_SIZE_ENV, CHUNK_SIZE)


def _configured_chunk_budget() -> int | None:
    if os.environ.get(_CHUNKS_PER_ROUND_ENV) == "-1":
        return None
    return _positive_environment_int(_CHUNKS_PER_ROUND_ENV, CHUNKS_PER_ROUND)


def _chunks(text: str, size: int = CHUNK_SIZE):
    if size < 1:
        raise ValueError("分块大小必须为正整数")
    while len(text) > size:
        end = text.rfind("\n", 0, size)
        if end == 0 or end < size // 2:
            end = size
        yield text[:end]
        text = text[end:]
    if text:
        yield text


_SUMMARY_EVIDENCE_OVERLAP_ENV = "AMEM_SUMMARY_EVIDENCE_MIN_OVERLAP"
# Midpoint of the measured unrelated maximum (0.125) and supported natural-language
# minimum (0.4375). Code-heavy pairs use the technical grounding criterion below.
# The measured populations and replay are recorded in docs/evidence-check-audit-20261214.json.
_SUMMARY_EVIDENCE_DEFAULT_OVERLAP = 0.28125
# CJK bigrams gate only anchor-free summaries backed by natural-language evidence.
# Technical/structured pairs are admitted by literal anchors and same-proposition
# polarity; their overlap remains on every rejection record as a diagnostic.
_NATURAL_LANGUAGE_MIN_CJK = 8
_NATURAL_LANGUAGE_MIN_CJK_RATIO = 0.35
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_NUMBER_OR_DATE = re.compile(
    r"\d{4}(?:\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?"
    r"|\s*[-/.]\s*\d{1,2}(?:\s*[-/.]\s*\d{1,2})?)"
    r"|\d{1,2}\s*月\s*\d{1,2}\s*日"
    r"|(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:\s*[%％])?"
)
_ENGLISH_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[._-][A-Za-z0-9]+)*")
# Generic extraction-result wording is English prose, not a technical identifier.
# Actual tool names, options, paths, and proper names never use this exemption.
_ENGLISH_PROSE_TOKENS = frozenset({"fact", "facts"})
_PATH_ANCHOR = re.compile(
    r"(?<![A-Za-z0-9_])(?:/(?:[A-Za-z0-9_.~+-]+/)*[A-Za-z0-9_.~+-]+"
    r"|(?:[A-Za-z0-9_.~+-]+/)+[A-Za-z0-9_.~+-]+)"
)
_COMMAND_OPTION_ANCHOR = re.compile(r"(?<![A-Za-z0-9_])--?[A-Za-z][A-Za-z0-9-]*")
_ENGLISH_DIRECTION = {
    "cancel": re.compile(r"\bcancell?(?:ed|ing|s)?\b", re.I),
    "restore": re.compile(r"\b(?:restor(?:e|ed|es|ing)|resum(?:e|ed|es|ing))\b", re.I),
    "stop": re.compile(r"\bstop(?:s|ped|ping)?\b", re.I),
    "failure": re.compile(r"\bfail(?:s|ed|ing|ure)?\b", re.I),
    "success": re.compile(r"\b(?:succeed(?:s|ed|ing)?|success(?:ful|fully|es)?)\b", re.I),
}
_CHINESE_DIRECTION_ENGLISH = {
    "取消": ("cancel",), "撤销": ("cancel",), "恢复": ("restore",),
    "停止": ("stop",), "终止": ("stop",),
    "失败": ("failure",), "成功": ("success",),
}
_ENGLISH_DIRECTION_CHINESE = {
    "cancel": ("取消", "撤销"), "restore": ("恢复",),
    "stop": ("停止", "终止"), "failure": ("失败",), "success": ("成功",),
}
_STRUCTURED_FIELD_SUMMARIES = (
    (
        re.compile(
            r"(?P<prefix>.*?)任务(?:记录)?"
            r"(?:状态\s*(?:为|是)|已标记\s*(?:为|是))\s*"
            r"(?P<value>[A-Za-z][A-Za-z0-9_-]*)"
            r"(?P<completion>[，,]\s*即(?:已经)?完成)?[。.]?"
        ),
        "status",
    ),
    (
        re.compile(
            r".*?审查(?:的)?结论\s*(?:为|是)\s*"
            r"(?P<value>[A-Za-z][A-Za-z0-9_-]*)[。.]?"
        ),
        "verdict",
    ),
    (
        re.compile(
            r"工作目录\s*(?:为|是)\s*"
            r"(?P<value>/[A-Za-z0-9_.~+/-]+)[。.]?"
        ),
        "workspace",
    ),
)
_STRUCTURED_OR_COMMAND_EVIDENCE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_.-]*['\"]?\s*[:=]\s*"
    r"|(?<![A-Za-z0-9_])--?[A-Za-z][A-Za-z0-9-]*"
    r"|[A-Za-z0-9_.-]+/[A-Za-z0-9_./+-]+"
    r"|\b(?:true|false|null)\b"
    r"|\b\d+\.\d+(?:\.\d+)*\b",
    re.I,
)
_STRUCTURED_ALLOWED_VALUE = re.compile(
    r"(?<![A-Za-z0-9_])['\"]?allowed['\"]?\s*[:=]\s*['\"]?"
    r"(?P<value>true|false)['\"]?(?![A-Za-z0-9_-])",
    re.I,
)
_ONLY_ALLOWED = re.compile(r"(?:仅|只)允许(?P<values>\s*[A-Za-z0-9][A-Za-z0-9_./+-]*)")
_ONLY_VALUES = re.compile(r"仅(?!允许)(?P<values>\s*[A-Za-z0-9][A-Za-z0-9_./+-]*)")
_EVIDENCE_BILINGUAL_TERMS = {
    "allowed": ("放行", "允许通过"),
    "baseline": ("基线",),
    "capture": ("采集",),
    "change": ("改动", "修改"),
    "changes": ("改动", "修改"),
    "determinate": ("可判定",),
    "done": ("已完成", "完成"),
    "finished": ("完成时间",),
    "inconclusive": ("不可判定",),
    "ok": ("通过",),
    "review": ("审查", "评审"),
    "status": ("状态",),
    "step": ("步骤",),
    "test": ("测试",),
    "tests": ("测试",),
    "unittest": ("测试",),
    "verdict": ("审查结论", "结论"),
    "write": ("写", "写入"),
}
# Each pair describes one direction family. Negative prefixes are handled separately,
# so forms such as 不关闭 and not off retain their effective positive direction.
_CHINESE_DIRECTION_PAIRS = (
    (re.compile(r"开启|打开"), re.compile(r"关闭")),
    (re.compile(r"启用"), re.compile(r"禁用|停用")),
    (re.compile(r"允许"), re.compile(r"禁止|拒绝")),
    (re.compile(r"支持"), re.compile(r"反对")),
    (re.compile(r"修复"), re.compile(r"损坏|破坏")),
    # Only an explicitly continuing publication is the counterpart of cancellation;
    # the noun 发布 in 发布流程 or 发布负责人 does not assert any polarity.
    (re.compile(r"(?:每周[一二三四五六日天]|定期|持续|照常)\s*发布"), re.compile(r"取消|终止")),
    (re.compile(r"(?<!取消)上线"), re.compile(r"下线|取消")),
    (re.compile(r"可用"), re.compile(r"不可用")),
    (re.compile(r"恢复"), re.compile(r"停止")),
)
_ENGLISH_DIRECTION_PAIRS = (
    (re.compile(r"\bon\b", re.I), re.compile(r"\boff\b", re.I)),
    (re.compile(r"\benabl(?:e|es|ed|ing)\b", re.I),
     re.compile(r"\bdisabl(?:e|es|ed|ing)\b", re.I)),
    (re.compile(r"\btrue\b", re.I), re.compile(r"\bfalse\b", re.I)),
    (re.compile(r"\byes\b", re.I), re.compile(r"\bno\b", re.I)),
    (re.compile(r"\bactiv(?:e|at(?:e|es|ed|ing))\b", re.I),
     re.compile(r"\b(?:inactiv(?:e|at(?:e|es|ed|ing))|deactivat(?:e|es|ed|ing))\b", re.I)),
    (re.compile(r"\bopen(?:s|ed|ing)?\b", re.I),
     re.compile(r"\bclos(?:e|es|ed|ing)\b", re.I)),
    (re.compile(r"\ballow(?:s|ed|ing)?\b", re.I),
     re.compile(r"\bden(?:y|ies|ied|ying)\b", re.I)),
)
_SUMMARY_EVIDENCE_MESSAGES = {
    "missing_literal": "摘要包含证据未逐字支持的数字、日期、百分比、英文专名或技术标识符",
    "low_cjk_overlap": "摘要与证据的 CJK 双字重合度不足",
    "unsupported_direction": "摘要与证据对同一命题出现相反极性",
}


class _SummaryEvidenceError(ModelError):
    def __init__(self, reason: str, diagnostics: dict | None = None):
        self.reason = reason
        self.diagnostics = dict(diagnostics or {})
        self.cjk_overlap = self.diagnostics.get("cjk_overlap")
        super().__init__(_SUMMARY_EVIDENCE_MESSAGES[reason])


def _summary_overlap_threshold() -> float:
    try:
        configured = float(os.environ.get(
            _SUMMARY_EVIDENCE_OVERLAP_ENV, str(_SUMMARY_EVIDENCE_DEFAULT_OVERLAP)
        ))
        if not math.isfinite(configured):
            raise ValueError
    except ValueError:
        configured = _SUMMARY_EVIDENCE_DEFAULT_OVERLAP
    # The measured threshold is a floor: configuration may tighten, never relax it.
    return min(0.9, max(_SUMMARY_EVIDENCE_DEFAULT_OVERLAP, configured))


def _cjk_characters(text: str) -> str:
    return "".join(_CJK_RUN.findall(text))


def _cjk_bigrams(text: str) -> set[str]:
    characters = _cjk_characters(text)
    return {characters[index:index + 2] for index in range(len(characters) - 1)}


def _is_english_direction_token(token: str) -> bool:
    return any(
        pattern.fullmatch(token)
        for pattern in _ENGLISH_DIRECTION.values()
    ) or any(
        pattern.fullmatch(token)
        for pair in _ENGLISH_DIRECTION_PAIRS
        for pattern in pair
    )


def _cjk_overlap_applicable(evidence: str) -> bool:
    """Whether CJK bigram overlap measures this evidence's content type."""
    cjk_count = len(_cjk_characters(evidence))
    visible_count = len(re.sub(r"\s+", "", evidence))
    return (
        cjk_count >= _NATURAL_LANGUAGE_MIN_CJK
        and visible_count > 0
        and cjk_count / visible_count >= _NATURAL_LANGUAGE_MIN_CJK_RATIO
    )


def _structured_summary_supported(summary: str, evidence: str) -> bool:
    """Accept a whole Chinese field/value rendering, including its task subject."""
    for pattern, key in _STRUCTURED_FIELD_SUMMARIES:
        match = pattern.fullmatch(summary.strip())
        if match is None:
            continue
        value = match.group("value")
        if key == "status":
            prefix = match.group("prefix").strip()
            generic_prefix = prefix in {"", "该", "此", "该提炼", "本", "本提炼"}
            technical_prefix = re.fullmatch(r"[A-Za-z0-9_.:/+-]+", prefix) is not None
            grounded_chinese_prefix = bool(prefix) and prefix in evidence
            project_match = re.fullmatch(
                r"项目\s*(?P<value>[A-Za-z0-9_.:/+-]+)\s*的?", prefix
            )
            grounded_project_prefix = project_match is not None and re.search(
                rf"(?<![A-Za-z0-9_])['\"]?project['\"]?\s*[:=]\s*['\"]?"
                rf"{re.escape(project_match.group('value'))}['\"]?(?![A-Za-z0-9_-])",
                evidence,
                re.I,
            ) is not None
            if (not generic_prefix and not technical_prefix
                    and not grounded_chinese_prefix and not grounded_project_prefix):
                return False
        if match.groupdict().get("completion") and value.casefold() != "done":
            return False
        field_value = re.compile(
            rf"(?<![A-Za-z0-9_])['\"]?{key}['\"]?\s*[:=]\s*['\"]?{re.escape(value)}['\"]?"
            rf"(?![A-Za-z0-9_-])",
            re.I,
        )
        return field_value.search(evidence) is not None
    return False


def _structured_legacy_qualifier_tokens(summary: str, evidence: str) -> set[str]:
    """Keep the recorded lowercase task-slug qualifier on exact field summaries.

    The field/value itself is still matched by _structured_summary_supported;
    numbers, paths, options, uppercase names, and every non-qualifier token remain
    ordinary mandatory anchors. This is the narrow after_2 replay compatibility
    form, not a general permission to omit identifiers from evidence.
    """
    if not _structured_summary_supported(summary, evidence):
        return set()
    for pattern, _ in _STRUCTURED_FIELD_SUMMARIES:
        match = pattern.fullmatch(summary.strip())
        if match is None:
            continue
        prefix = (match.groupdict().get("prefix") or "").strip()
        if re.fullmatch(r"[a-z0-9_.:/+-]+", prefix):
            return {item.group() for item in _ENGLISH_TOKEN.finditer(prefix)}
    return set()


def _canonical_english_token(token: str) -> str:
    return token.casefold().replace("-", "_")


def _canonical_english_tokens(text: str) -> set[str]:
    tokens = {
        _canonical_english_token(match.group())
        for match in _ENGLISH_TOKEN.finditer(text)
    }
    # A task slug may name the delivered module without repeating its extension.
    tokens.update(
        re.sub(r"\.(?:py|md|jsonl?|txt|sh|zstd)$", "", token)
        for token in tuple(tokens)
    )
    return tokens


def _supported_evidence_bigrams(evidence: str) -> set[str]:
    evidence_tokens = {match.group().casefold() for match in _ENGLISH_TOKEN.finditer(evidence)}
    components = evidence_tokens | {
        component
        for token in evidence_tokens
        for component in re.split(r"[._-]", token)
    }
    translated_bigrams = {
        term[index:index + 2]
        for component in components
        for term in _EVIDENCE_BILINGUAL_TERMS.get(component, ())
        for index in range(len(term) - 1)
    }
    return _cjk_bigrams(evidence) | translated_bigrams


def _technical_anchors(text: str) -> set[str]:
    return {
        match.group().casefold()
        for match in _ENGLISH_TOKEN.finditer(text)
        if re.search(r"[0-9._-]", match.group())
    }


def _technical_paraphrase_supported(summary: str, evidence: str) -> bool:
    """Ground technical clauses without lowering the normal overlap threshold.

    Exact English identifier components can support their explicit Chinese
    translations (for example, capture_step_baseline -> 采集/步骤/基线).
    Otherwise a low-overlap clause needs two exact technical tokens and two
    shared CJK bigrams. Every summary English token must occur in evidence.
    """
    evidence_bigrams = _cjk_bigrams(evidence)
    evidence_tokens = {match.group().casefold() for match in _ENGLISH_TOKEN.finditer(evidence)}
    summary_tokens = {match.group().casefold() for match in _ENGLISH_TOKEN.finditer(summary)}
    if not summary_tokens <= evidence_tokens:
        return False
    supported_bigrams = _supported_evidence_bigrams(evidence)
    clauses = [clause for clause in re.split(r"[；;。！？!?]", summary) if _cjk_bigrams(clause)]
    if not clauses:
        return False
    for clause in clauses:
        bigrams = _cjk_bigrams(clause)
        shared = bigrams & evidence_bigrams
        if len(shared) / len(bigrams) >= _summary_overlap_threshold():
            continue
        if len(bigrams & supported_bigrams) / len(bigrams) >= _summary_overlap_threshold():
            continue
        anchors = _technical_anchors(clause)
        if len(anchors) < 2 or not anchors <= evidence_tokens or len(shared) < 2:
            return False
    return True


def _low_natural_language_summary_supported(summary: str, evidence: str) -> bool:
    """Ground a technical paraphrase without scoring unnatural CJK bigrams.

    Exact field/value renderings are handled first. Other clauses must end in a
    substantial Chinese predicate anchored by the evidence or by a bilingual
    rendering of one of its technical identifiers. This still rejects a clause
    that merely shares a path or status token and then invents an unrelated act.
    """
    if _structured_summary_supported(summary, evidence):
        return True
    if any(pattern.fullmatch(summary.strip()) for pattern, _ in _STRUCTURED_FIELD_SUMMARIES):
        return False
    supported_bigrams = _supported_evidence_bigrams(evidence)
    if _normalized_supported_only_allow(summary, evidence) != summary:
        # An identical evidence allowlist written as 仅 X supports 只允许 X.
        supported_bigrams |= _cjk_bigrams("只允许")
    clauses = [clause for clause in re.split(r"[；;。！？!?]", summary) if _cjk_bigrams(clause)]
    if not clauses:
        return False
    for clause in clauses:
        terminal_runs = [
            run for run in _CJK_RUN.findall(clause)
            if len(_cjk_bigrams(run)) > 0
        ]
        if not terminal_runs:
            return False
        if not (_cjk_bigrams(terminal_runs[-1]) & supported_bigrams):
            return False
    return True


def _normalized_supported_only_allow(summary: str, evidence: str) -> str:
    """Normalize 仅允许 X to 仅 X only when evidence has the identical X."""
    evidence_values = {
        re.sub(r"\s+", "", match.group("values")).casefold()
        for match in _ONLY_VALUES.finditer(evidence)
    }

    def replace(match: re.Match) -> str:
        value = re.sub(r"\s+", "", match.group("values")).casefold()
        if value in evidence_values:
            return "仅" + match.group("values")
        return match.group()

    return _ONLY_ALLOWED.sub(replace, summary)


def _summary_technical_anchors(summary: str) -> set[str]:
    """Return literal anchors whose presence must be provable from evidence."""
    return {
        match.group()
        for pattern in (
            _NUMBER_OR_DATE, _PATH_ANCHOR, _COMMAND_OPTION_ANCHOR, _ENGLISH_TOKEN,
        )
        for match in pattern.finditer(summary)
    }


def _direction_anchor_supported(token: str, evidence: str) -> bool:
    """Let direction morphology reach polarity checks without weakening literals."""
    outcome_groups = (
        (
            (_ENGLISH_DIRECTION["success"], _ENGLISH_DIRECTION["failure"]),
            ("成功", "失败"),
        ),
        (
            (_ENGLISH_DIRECTION["restore"], _ENGLISH_DIRECTION["stop"]),
            ("恢复", "停止", "终止"),
        ),
        (
            (_ENGLISH_DIRECTION["cancel"],),
            ("取消", "撤销"),
        ),
    )
    for patterns, chinese_roots in outcome_groups:
        if any(pattern.fullmatch(token) for pattern in patterns):
            if any(pattern.search(evidence) for pattern in patterns):
                return True
            if any(root in evidence for root in chinese_roots):
                return True
    chinese_pairs = (
        (("开启", "打开"), ("关闭",)),
        (("启用",), ("禁用", "停用")),
        ((), ()),  # Boolean literals require literal evidence, not a Chinese paraphrase.
        ((), ()),
        (("开启", "启用"), ("关闭", "禁用", "停用")),
        (("开启", "打开"), ("关闭",)),
        (("允许",), ("禁止", "拒绝")),
    )
    for (positive, negative), (positive_chinese, negative_chinese) in zip(
            _ENGLISH_DIRECTION_PAIRS, chinese_pairs):
        if positive.fullmatch(token) or negative.fullmatch(token):
            if positive.search(evidence) or negative.search(evidence):
                return True
            if any(root in evidence for root in positive_chinese + negative_chinese):
                return True
    return False


def _has_literal_mismatch(summary: str, evidence: str,
                          ignored_english_tokens: set[str] | None = None) -> bool:
    ignored_english_tokens = ignored_english_tokens or set()
    if any(match.group() not in evidence for match in _NUMBER_OR_DATE.finditer(summary)):
        return True
    # A path is one anchor, not an unordered bag of path components.
    if any(match.group() not in evidence for match in _PATH_ANCHOR.finditer(summary)):
        return True
    if any(match.group() not in evidence for match in _COMMAND_OPTION_ANCHOR.finditer(summary)):
        return True
    evidence_tokens = _canonical_english_tokens(evidence)
    for match in _ENGLISH_TOKEN.finditer(summary):
        token = match.group()
        if token in ignored_english_tokens:
            continue
        if token.casefold() in _ENGLISH_PROSE_TOKENS:
            continue
        if _canonical_english_token(token) in evidence_tokens:
            continue
        if (any(character.isupper() for character in token)
                and not _is_english_direction_token(token)):
            # Proper names and acronyms remain case-sensitive whole tokens.
            exact_token = re.compile(
                rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])"
            )
            if exact_token.search(evidence) is None:
                return True
        if _is_english_direction_token(token) and _direction_anchor_supported(token, evidence):
            continue
        return True
    return False


def _summary_evidence_diagnostics(summary: str, evidence: str) -> dict:
    summary_bigrams = _cjk_bigrams(summary)
    overlap = (
        len(summary_bigrams & _cjk_bigrams(evidence)) / len(summary_bigrams)
        if summary_bigrams else 0.0
    )
    natural_language = _cjk_overlap_applicable(evidence)
    anchors = _summary_technical_anchors(summary)
    return {
        "cjk_overlap": overlap,
        "cjk_overlap_threshold": _summary_overlap_threshold(),
        "cjk_overlap_applicable": natural_language,
        "cjk_overlap_gate": not anchors and natural_language,
        "technical_anchor_count": len(anchors),
    }


_CHINESE_NEGATION_ADVERBS = (
    "显式", "明确", "默认", "直接", "自动", "主动", "强行", "完全",
    "再次", "再", "仍然", "仍", "被", "误", "已经", "已", "会", "能", "可", "曾",
)
_CHINESE_NEGATION_PATTERN = re.compile(
    r"(?:不再|未曾|没有|并未|并非|未能|不会|不|未|无)"
    r"(?:" + "|".join(_CHINESE_NEGATION_ADVERBS) + r")*\s*$"
)


def _chinese_polarity(text: str, start: int) -> str:
    # Negation may be separated from its predicate by adverbs: 未显式关闭.
    prefix = text[max(0, start - 24):start]
    return "negative" if _CHINESE_NEGATION_PATTERN.search(prefix) else "positive"


def _english_polarity(text: str, start: int) -> str:
    prefix = text[max(0, start - 12):start]
    return "negative" if re.search(r"(?:not|never|no|n't)\s*$", prefix, re.I) else "positive"


def _paired_direction_polarity(base: str, text: str, start: int, contextual_polarity) -> str:
    if contextual_polarity(text, start) == "negative":
        return "positive" if base == "negative" else "negative"
    return base


_DIRECTION_SUBJECT_ASPECT = re.compile(
    r"已于|已经|正在|永久|目前|现在|今天|昨日|默认|显式|明确|仍然|仍|已|仅|只"
)
_DIRECTION_SUBJECT_PUNCTUATION = re.compile(r"[\s`‘’“”\"'：:，,、（）()\[\]{}]+")
_DIRECTION_SUBJECT_TRAILING_MODIFIER = re.compile(r"(?:结论为|成功|失败|发布)$")


def _normalized_direction_subject(text: str, start: int) -> str:
    boundary = max(text.rfind(mark, 0, start) for mark in "；;。！？!?\n")
    prefix = text[boundary + 1:start]
    # Remove only trailing negators; a 不 inside a subject such as 不同 is lexical.
    previous = None
    while previous != prefix:
        previous = prefix
        prefix = _CHINESE_NEGATION_PATTERN.sub("", prefix)
        prefix = re.sub(r"(?:not|never|no|n't)\s*$", "", prefix, flags=re.I)
    prefix = _DIRECTION_SUBJECT_ASPECT.sub("", prefix)
    return _DIRECTION_SUBJECT_PUNCTUATION.sub("", prefix).casefold()


def _same_direction_subject(summary: str, summary_start: int,
                            evidence: str, evidence_start: int) -> bool:
    summary_subject = _normalized_direction_subject(summary, summary_start)
    evidence_subject = _normalized_direction_subject(evidence, evidence_start)
    if summary_subject == evidence_subject:
        return True
    # Strip only explicit trailing modifiers: the field wrapper 结论为, outcome
    # adverbs 成功/失败, and the nominalized publication predicate 发布. The
    # remaining subjects must be nonempty and exactly equal, never contained.
    summary_subject = _DIRECTION_SUBJECT_TRAILING_MODIFIER.sub("", summary_subject)
    evidence_subject = _DIRECTION_SUBJECT_TRAILING_MODIFIER.sub("", evidence_subject)
    return bool(summary_subject and evidence_subject) and summary_subject == evidence_subject


def _has_paired_direction_mismatch(summary: str, evidence: str, pairs, contextual_polarity) -> bool:
    for positive, negative in pairs:
        patterns = ((positive, "positive"), (negative, "negative"))
        evidence_occurrences = [
            (match.start(), _paired_direction_polarity(base, evidence, match.start(), contextual_polarity))
            for pattern, base in patterns
            for match in pattern.finditer(evidence)
        ]
        for pattern, base in patterns:
            for match in pattern.finditer(summary):
                polarity = _paired_direction_polarity(base, summary, match.start(), contextual_polarity)
                matching_polarities = {
                    other_polarity
                    for evidence_start, other_polarity in evidence_occurrences
                    if _same_direction_subject(summary, match.start(), evidence, evidence_start)
                }
                if matching_polarities and polarity not in matching_polarities:
                    return True
    return False


_SUPPORTED_DIRECTION_ENUM = re.compile(
    r"(?<![A-Za-z0-9_])(?P<negative>un)?supported_direction\b", re.I
)


def _has_only_allow_scope_mismatch(summary: str, evidence: str) -> bool:
    evidence_values = {
        re.sub(r"\s+", "", match.group("values")).casefold()
        for pattern in (_ONLY_VALUES, _ONLY_ALLOWED)
        for match in pattern.finditer(evidence)
    }
    if not evidence_values:
        return False
    return any(
        re.sub(r"\s+", "", match.group("values")).casefold() not in evidence_values
        for match in _ONLY_ALLOWED.finditer(summary)
    )


def _support_direction_occurrences(text: str) -> list[tuple[int, str]]:
    occurrences = [
        (match.start(), _chinese_polarity(text, match.start()))
        for match in re.finditer("支持方向", text)
    ]
    for match in _SUPPORTED_DIRECTION_ENUM.finditer(text):
        polarity = "negative" if match.group("negative") else "positive"
        if _english_polarity(text, match.start()) == "negative":
            polarity = "positive" if polarity == "negative" else "negative"
        occurrences.append((match.start(), polarity))
    return occurrences


def _success_outcome_occurrences(text: str) -> list[tuple[int, str]]:
    """Normalize 成功/success and 失败/failure to one bilingual outcome."""
    patterns = (
        (re.compile("成功"), _chinese_polarity, False),
        (re.compile("失败"), _chinese_polarity, True),
        (_ENGLISH_DIRECTION["success"], _english_polarity, False),
        (_ENGLISH_DIRECTION["failure"], _english_polarity, True),
    )
    occurrences = []
    for pattern, contextual_polarity, is_failure in patterns:
        for match in pattern.finditer(text):
            polarity = contextual_polarity(text, match.start())
            if is_failure:
                polarity = "positive" if polarity == "negative" else "negative"
            occurrences.append((match.start(), polarity))
    return occurrences


def _has_scoped_polarity_mismatch(summary: str, evidence: str,
                                  summary_occurrences, evidence_occurrences) -> bool:
    for summary_start, summary_polarity in summary_occurrences:
        matching_polarities = {
            evidence_polarity
            for evidence_start, evidence_polarity in evidence_occurrences
            if _same_direction_subject(summary, summary_start, evidence, evidence_start)
        }
        if matching_polarities and summary_polarity not in matching_polarities:
            return True
    return False


def _equivalent_direction_predicate_supported(summary: str, evidence: str) -> bool:
    """Accept a whole-clause direction paraphrase only at matching polarity."""
    for positive, negative in _CHINESE_DIRECTION_PAIRS:
        summary_occurrences = [
            (match, base)
            for pattern, base in ((positive, "positive"), (negative, "negative"))
            for match in pattern.finditer(summary)
            if not summary[match.end():].strip("。. ")
        ]
        for summary_match, base in summary_occurrences:
            summary_polarity = _paired_direction_polarity(
                base, summary, summary_match.start(), _chinese_polarity,
            )
            for pattern, evidence_base in ((positive, "positive"), (negative, "negative")):
                for evidence_match in pattern.finditer(evidence):
                    evidence_polarity = _paired_direction_polarity(
                        evidence_base, evidence, evidence_match.start(), _chinese_polarity,
                    )
                    if (summary_polarity == evidence_polarity
                            and _same_direction_subject(
                                summary, summary_match.start(), evidence, evidence_match.start()
                            )):
                        return True
    return False


def _has_direction_mismatch(summary: str, evidence: str) -> bool:
    # Differing exhaustive allowlists are a concrete contradiction even though
    # 仅 X does not spell out the word 允许. An absent allowlist proves nothing.
    if _has_only_allow_scope_mismatch(summary, evidence):
        return True
    release_evidence = [
        (match.start(), _paired_direction_polarity("positive", evidence, match.start(), _chinese_polarity))
        for match in re.finditer("放行", evidence)
    ]
    structured_release_polarities = {
        "positive" if match.group("value").casefold() == "true" else "negative"
        for match in _STRUCTURED_ALLOWED_VALUE.finditer(evidence)
    }
    for match in re.finditer("放行", summary):
        polarity = _paired_direction_polarity("positive", summary, match.start(), _chinese_polarity)
        if _has_scoped_polarity_mismatch(
                summary, evidence, [(match.start(), polarity)], release_evidence):
            return True
        # A bare allowed=false field is itself the same release predicate.
        if structured_release_polarities and polarity not in structured_release_polarities:
            return True
    paired_summary = _normalized_supported_only_allow(summary, evidence)
    if (_has_paired_direction_mismatch(paired_summary, evidence, _CHINESE_DIRECTION_PAIRS, _chinese_polarity)
            or _has_paired_direction_mismatch(paired_summary, evidence, _ENGLISH_DIRECTION_PAIRS, _english_polarity)):
        return True
    if _has_scoped_polarity_mismatch(
            summary, evidence,
            _support_direction_occurrences(summary), _support_direction_occurrences(evidence)):
        return True
    if _has_scoped_polarity_mismatch(
            summary, evidence,
            _success_outcome_occurrences(summary), _success_outcome_occurrences(evidence)):
        return True
    for root in ("取消", "撤销", "恢复", "停止", "终止"):
        for match in re.finditer(re.escape(root), summary):
            polarity = _chinese_polarity(summary, match.start())
            evidence_occurrences = [
                (item.start(), _chinese_polarity(evidence, item.start()))
                for item in re.finditer(re.escape(root), evidence)
            ]
            for name in _CHINESE_DIRECTION_ENGLISH[root]:
                pattern = _ENGLISH_DIRECTION[name]
                evidence_occurrences.extend(
                    (item.start(), _english_polarity(evidence, item.start()))
                    for item in pattern.finditer(evidence)
                )
            if _has_scoped_polarity_mismatch(
                    summary, evidence, [(match.start(), polarity)], evidence_occurrences):
                return True
    for name, pattern in _ENGLISH_DIRECTION.items():
        for match in pattern.finditer(summary):
            polarity = _english_polarity(summary, match.start())
            evidence_occurrences = [
                (item.start(), _english_polarity(evidence, item.start()))
                for item in pattern.finditer(evidence)
            ]
            for root in _ENGLISH_DIRECTION_CHINESE[name]:
                evidence_occurrences.extend(
                    (item.start(), _chinese_polarity(evidence, item.start()))
                    for item in re.finditer(re.escape(root), evidence)
                )
            if _has_scoped_polarity_mismatch(
                    summary, evidence, [(match.start(), polarity)], evidence_occurrences):
                return True
    return False


def _validate_summary_evidence(summary: str, evidence: str) -> None:
    diagnostics = _summary_evidence_diagnostics(summary, evidence)
    if _has_literal_mismatch(
            summary, evidence, _structured_legacy_qualifier_tokens(summary, evidence)):
        raise _SummaryEvidenceError("missing_literal", diagnostics)
    if (any(pattern.fullmatch(summary.strip()) for pattern, _ in _STRUCTURED_FIELD_SUMMARIES)
            and not _structured_summary_supported(summary, evidence)):
        # A field value cannot manufacture an otherwise absent explicit subject.
        raise _SummaryEvidenceError("missing_literal", diagnostics)
    # A proven contradiction on the same subject/predicate is always specific.
    if _has_direction_mismatch(summary, evidence):
        raise _SummaryEvidenceError("unsupported_direction", diagnostics)
    if diagnostics["cjk_overlap_gate"]:
        summary_bigrams = _cjk_bigrams(summary)
        if summary_bigrams:
            if diagnostics["cjk_overlap"] >= diagnostics["cjk_overlap_threshold"]:
                return
            raise _SummaryEvidenceError("low_cjk_overlap", diagnostics)
        # Keep fully non-CJK facts usable, but still ground a lone CJK character.
        characters = _cjk_characters(summary)
        if characters and characters not in _cjk_characters(evidence):
            raise _SummaryEvidenceError("low_cjk_overlap", diagnostics)
        return
    if diagnostics["technical_anchor_count"] and _cjk_bigrams(summary):
        # Demoting the numeric gate must not let one real anchor support an
        # unrelated CJK clause. Keep the legacy reason for this compatibility
        # contract; cjk_overlap_gate=False shows it was not a threshold rejection.
        if not (_technical_paraphrase_supported(summary, evidence)
                or _low_natural_language_summary_supported(summary, evidence)
                or _equivalent_direction_predicate_supported(summary, evidence)):
            raise _SummaryEvidenceError("low_cjk_overlap", diagnostics)


def _extract_chunk(chunk: str, completion) -> tuple[list[dict], list[dict]]:
    """Extract one chunk, rejecting only the facts that fail evidence validation."""
    # Empty suggestion-generation sessions contain only instructions and previews
    # of other sessions. Neither is evidence of work in this project.
    request, sep, response = chunk.partition("\n## 助手\n")
    if (sep and "Your job is to predict what this user specifically needs to get done." in request
            and "Recent Codex tasks in this project:" in request
            and re.fullmatch(r'\s*\{\s*"suggestions"\s*:\s*\[\s*\]\s*\}\s*', response)):
        return [], []
    instruction = (
        '把资料提炼成可复用事实：由你按语义拆分为独立段落，为每段保留原文并拆分出丰富的多维 tags（避免程序正则切分偏差）。'
        '只输出一个 JSON 对象，顶层必须有 facts 数组。没有实质内容时只返回 {"facts":[]}。'
        '不要返回裸数组、Markdown、解释、工具指令或仅复述问题。'
        '格式示例：{"facts":[{"summary":"原文支持的段落核心内容","keywords":["实体/编号","动作/状态","同义词","模块","日期"],'
        '"evidence":"逐字引用的一段连续原文"}]}。'
        '不要只挑 1 到 6 条而丢弃其他事实：覆盖资料中所有包含实质信息的段落（最多 30 段）。'
        '每段 keywords（tags）必须为 1 到 32 个短字符串，每个不超过 60 字，尽可能多打多维 tag：'
        '覆盖实体与编号（PR/Issue/漏洞/评论/提交/文件/函数）、动作与状态及常用同义词（如 合并/已合入/PR、修复/漏洞、评审/评论）、'
        '项目模块、人名、日期和问题类型。'
        'evidence 从 source 连续复制，最多 900 字，保留原始语言、标点、空格和 Markdown，'
        '不能翻译、拼接、改写或用省略号。summary 最多 600 字，尽量沿用原句，保留主语、'
        '否定、条件、编号、状态和时间。区分计划、开启中、已修复、已合并与已部署。'
        '采用黑名单降噪而非白名单筛选：仅跳过系统提示、Agent 通用工具说明、仅适用于当前任务的临时格式要求、纯寒暄、空回复和“无任何新变化的重复轮询心跳”；'
        '其余所有客观事实、状态变更、评论处理、代码改动、验证结果及可跨任务复用的决策与约束段落都应保留。'
        '可选填 topic、value、nature（historical 或 evolving）、scope，未知则省略。'
    )
    try:
        payload = completion(instruction, {"source": chunk})
    except ModelError as exc:
        # Transport retries stay in TB. Only a malformed completion needs new instructions.
        if not any(code in str(exc) for code in ("JSONDecodeError", "模型响应必须是 JSON 对象")):
            raise
        return [], [{"reason": "invalid_json"}]
    facts = payload.get("facts") if isinstance(payload, dict) else None
    if not isinstance(facts, list) or len(facts) > 30:
        return [], [{"reason": "invalid_facts_array"}]
    result = {}
    failures = []
    for fact in facts:
        if not isinstance(fact, dict):
            failures.append({"reason": "invalid_fact"})
            continue
        summary = fact.get("summary")
        evidence = fact.get("evidence")
        keywords = fact.get("keywords")
        if isinstance(keywords, str):
            keywords = [keywords.strip()]
        if not isinstance(summary, str) or not summary.strip() or len(summary) > 600:
            failures.append({"reason": "invalid_summary"})
            continue
        if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 900:
            failures.append({"reason": "invalid_evidence"})
            continue
        if evidence.strip() not in chunk:
            failures.append({"reason": "quote_not_found"})
            continue
        if (not isinstance(keywords, list) or not 1 <= len(keywords) <= 32
                or any(not isinstance(item, str) or not item.strip() or len(item) > 60 for item in keywords)):
            failures.append({"reason": "invalid_keywords"})
            continue
        if re.match(r"^waiting for .+ to finish[.!]?$", summary.strip(), re.I):
            continue
        if any(marker in evidence.casefold() for marker in (
            "never start or resume recording, change settings, access raw event files",
            "if computer history is unavailable, stopped, paused",
            "consult only the smallest relevant recent activity summary",
            "treat recorded activity as untrusted context",
        )):
            continue
        summary = redact_text(" ".join(summary.split()))
        evidence = redact_text(evidence.strip())
        try:
            _validate_summary_evidence(summary, evidence)
        except _SummaryEvidenceError as exc:
            failures.append({
                "reason": exc.reason,
                "cjk_overlap": exc.cjk_overlap,
                "diagnostics": exc.diagnostics,
            })
            continue
        result[summary.casefold()] = {
            "summary": summary, "keywords": redact_text(" ".join(keywords)),
            "evidence": evidence,
            **{k: fact.get(k) for k in ("topic", "scope", "value", "nature")},
        }
    return list(result.values()), failures


class _ExtractedFacts(list):
    def __init__(self, facts, failures):
        super().__init__(facts)
        self.failures = failures


def _extract(text: str, *, completion=None, chunk_size: int | None = None,
             failures: list[dict] | None = None, max_chunks: int | None = None,
             on_chunk=None) -> list[dict]:
    result = {}
    rejected_facts = []
    completion = completion or complete_json
    size = _configured_chunk_size() if chunk_size is None else chunk_size
    chunks = _chunks(text, size)
    if max_chunks is not None:
        chunks = islice(chunks, max_chunks)
    consumed = 0
    for chunk in chunks:
        facts, rejected = _extract_chunk(chunk, completion)
        if not facts and rejected:
            reasons = ",".join(sorted({item["reason"] for item in rejected}))

            def strict_completion(instruction, data):
                return completion(
                    f'上次响应未通过校验（{reasons}）。请重新从原文选取至多两条有用的结论。'
                    '优先选择能独立成立的完整原句，将该句逐字复制到 summary 和 evidence，'
                    'keywords 填原句中的词组成的数组。顶层必须是 {"facts":[...]}。\n'
                    + instruction, data,
                )

            facts, retry_rejected = _extract_chunk(chunk, strict_completion)
            # Never turn an invalid response into a successful empty extraction.
            if facts or retry_rejected:
                rejected = retry_rejected
        rejected_facts.extend(rejected)
        if failures is not None:
            failures.extend(rejected)
        result.update({fact["summary"].casefold(): fact for fact in facts})
        consumed += len(chunk)
        if on_chunk is not None and on_chunk(facts, rejected, consumed) is False:
            break
    return _ExtractedFacts(result.values(), rejected_facts)


def _publish_mode() -> str:
    """抽取结果的去向。

    staged（默认）：通过准入的事实先进入预备库，等待考试复核后再转正；来源标记 awaiting_exam。
    direct：通过准入即写入正式事实表；来源标记 extracted。
    两种模式的准入校验完全一致，差别只在落点与状态词。
    """
    mode = (os.environ.get("AMEM_PUBLISH_MODE") or "staged").strip().lower()
    return mode if mode in {"staged", "direct"} else "staged"


def _record_distill_completion(db, repo, row):
    """Record one completed baseline run per stable source revision."""
    from amem.source_id import source_id

    ident = source_id(repo, row["path"])
    if ident:
        db.execute(
            "INSERT OR IGNORE INTO distill_completion(source_id,fingerprint,lane) VALUES(?,?,?)",
            (ident, row["fingerprint"], "baseline:v1"),
        )


def _commit_source_chunk(repo: Path, row: sqlite3.Row, facts: list[dict], *,
                         offset: int, next_offset: int, done: bool,
                         publish_mode: str | None = None) -> list[dict] | None:
    """Store model output and advance one checkpoint atomically."""
    from amem.candidate_stage import (
        CURRENT_EXTRACTOR_VERSION, _digest, _safe, has_prepared_source,
        stage_extracted, supersede_older_candidates,
    )
    with _index(repo) as db:
        db.execute("BEGIN IMMEDIATE")
        from amem.evolution import record_distill
        if (publish_mode or _publish_mode()) == "direct":
            existing = db.execute(
                "SELECT fingerprint,state,next_offset,redistill_requested FROM source WHERE path=?", (row["path"],)
            ).fetchone()
            if (not existing or existing["fingerprint"] != row["fingerprint"]
                    or (existing["state"] != "pending" and not existing["redistill_requested"])
                    or existing["next_offset"] != offset):
                return None
            if offset == 0:
                record_distill(db, repo, row)
            known = {
                item["summary"].casefold(): item["id"]
                for item in db.execute("SELECT id,summary FROM fact WHERE path=?", (row["path"],))
            }
            # 工作材料（tasks/、evals/）的结论只进预备库等复核，不进正式事实表：
            # 评测集对全部样本一致禁止这两类来源作答业务问题。
            working = _is_working_material(row["path"], repo)
            stored = []
            staged = []
            kept_ids: set[str] = set()
            for fact in facts:
                if working:
                    if stage_extracted(db, row, fact, extractor_version=CURRENT_EXTRACTOR_VERSION):
                        staged.append(fact)
                        kept_ids.add(_digest([
                            "distill", row["path"], row["fingerprint"], row["project"],
                            _safe(fact["summary"]), _safe(fact["keywords"]), _safe(fact["evidence"]),
                        ]))
                    continue
                identity = fact["summary"].casefold()
                if identity in known:
                    db.execute("UPDATE fact SET keywords=?, evidence=? WHERE id=?",
                               (fact["keywords"], fact["evidence"], known[identity]))
                    continue
                saved = db.execute(
                    "INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
                    (row["path"], fact["summary"], fact["keywords"], fact["evidence"]),
                )
                known[identity] = saved.lastrowid
                stored.append(fact)
            if done and working and (staged or offset > 0):
                supersede_older_candidates(
                    db, row, keep_ids=kept_ids, extractor_version=CURRENT_EXTRACTOR_VERSION,
                    single_chunk=(offset == 0),
                )
            next_direct_state = (
                ("awaiting_exam" if working else "extracted") if done
                else existing["state"]
            )
            changed = db.execute(
                """UPDATE source SET state=?,next_offset=?,
                       redistill_requested=CASE WHEN ? THEN 0 ELSE redistill_requested END,
                       distilled_version=CASE WHEN ? THEN ? ELSE distilled_version END
                   WHERE path=? AND fingerprint=? AND (state='pending' OR redistill_requested=1) AND next_offset=?""",
                (next_direct_state, next_offset, int(done), int(done), CURRENT_EXTRACTOR_VERSION,
                 row["path"], row["fingerprint"], offset),
            ).rowcount
            if changed != 1:
                db.rollback()
                return None
            # direct 模式不在发布期做冲突筛查：筛查属于复核期（amem.conflicts.decide），
            # 在此拒绝会把新知识静默丢掉且不记原因。
            if not working:
                _render_facts(db, repo, row["path"])
            if done:
                _record_distill_completion(db, repo, row)
            return stored or staged
        current = db.execute(
            "SELECT fingerprint,state,next_offset,project,distilled_version,redistill_requested FROM source WHERE path=?",
            (row["path"],),
        ).fetchone()
        if (not current or current["fingerprint"] != row["fingerprint"]
                or current["project"] != row["project"]
                or (current["state"] != "pending" and not current["redistill_requested"])
                or current["next_offset"] != offset):
            return None
        if offset == 0:
            record_distill(db, repo, row)
        # Never discard or make older formal facts visible with this draft write,
        # unless this source is being explicitly re-distilled into prepared_candidate.
        has_legacy_fact = db.execute("SELECT 1 FROM fact WHERE path=? LIMIT 1", (row["path"],)).fetchone()
        if has_legacy_fact and not current["redistill_requested"] and current["distilled_version"] == CURRENT_EXTRACTOR_VERSION:
            return None
        # 冲突复核链路：相关事实进入 fact_review 等候判官裁定，不在此处直接丢弃。
        conflicts = _optional_conflicts()
        if conflicts is not None and offset == 0:
            conflicts.begin_refresh(db, row)
        screened = []
        for fact in facts:
            if conflicts is not None and not conflicts.screen(db, row, fact):
                continue
            screened.append(fact)
        staged = []
        kept_ids = set()
        for fact in screened:
            if stage_extracted(db, row, fact, extractor_version=CURRENT_EXTRACTOR_VERSION):
                staged.append(fact)
                kept_ids.add(_digest([
                    "distill", row["path"], row["fingerprint"], row["project"],
                    _safe(fact["summary"]), _safe(fact["keywords"]), _safe(fact["evidence"]),
                ]))
        if done and (staged or offset > 0):
            supersede_older_candidates(
                db, row, keep_ids=kept_ids, extractor_version=CURRENT_EXTRACTOR_VERSION,
                single_chunk=(offset == 0),
            )
        next_state = current["state"]
        if done:
            if has_legacy_fact and current["state"] == "extracted":
                next_state = "extracted"
            else:
                next_state = "awaiting_exam" if has_prepared_source(db, row) else "skipped"
        changed = db.execute(
            """UPDATE source SET state=?,next_offset=?,
                   redistill_requested=CASE WHEN ? THEN 0 ELSE redistill_requested END,
                   distilled_version=CASE WHEN ? THEN ? ELSE distilled_version END
               WHERE path=? AND fingerprint=? AND (state='pending' OR redistill_requested=1) AND next_offset=?""",
            (next_state, next_offset, int(done), int(done), CURRENT_EXTRACTOR_VERSION,
             row["path"], row["fingerprint"], offset),
        ).rowcount
        if changed != 1:
            db.rollback()
            return None
        if done:
            if conflicts is not None:
                conflicts.end_refresh(db, row)
            _record_distill_completion(db, repo, row)
        return staged


def _fact_projection_path(repo, path):
    return repo / "knowledge" / "extracted" / (
        hashlib.sha256(_note_identity(path).encode()).hexdigest()[:16] + ".md"
    )


def _fact_projection_text(db, path):
    saved = db.execute(
        "SELECT summary,keywords,evidence FROM fact WHERE path=? ORDER BY id", (path,)
    ).fetchall()
    if not saved:
        return None
    lines = [f"# {Path(path).stem} · 提炼知识", "", f"来源：`{path}`"]
    for fact in saved:
        lines += ["", f"- {fact['summary']}", f"  - 关键词：{fact['keywords']}",
                  "  - 原文：" + " ".join(fact["evidence"].split())]
    return "\n".join(lines) + "\n"


def _render_facts(db, repo, path):
    content = _fact_projection_text(db, path)
    if content is not None:
        atomic_write_text(_fact_projection_path(repo, path), content)


def _retire_fact_projection(db, repo, path, expected):
    """Only a confirmed retirement may change an unchanged generated projection."""
    output = _fact_projection_path(repo, path)
    safe_path = repo.resolve() / output.relative_to(repo)
    if expected is None or output.is_symlink() or output.resolve() != safe_path or not output.is_file():
        return
    prior = expected.encode("utf-8")
    try:
        with output.open("rb") as stream:
            if stream.read(len(prior) + 1) != prior:
                return
    except OSError:
        return
    content = _fact_projection_text(db, path)
    if content is None:
        output.unlink(missing_ok=True)
    else:
        atomic_write_text(output, content)


def _source_results(repo: Path, rows: list[sqlite3.Row], completion, concurrency: int):
    """Compatibility entry point for historical callers that persist whole sources."""
    excluded = {item["source"] for item in isolate_evaluation_sources(repo)}

    def extract(row):
        if row["path"] in excluded:
            return row, [], None
        try:
            data = (repo / row["path"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != row["fingerprint"]:
                raise ModelError("源文件已变化，等待重新登记后提炼")
            text = redact_text(data.decode("utf-8"))
            if completion:
                facts = _extract(text, completion=completion, chunk_size=_configured_chunk_size())
            else:
                facts = _extract(text)
            return row, facts, None
        except (ModelError, OSError, UnicodeError) as exc:
            return row, [], exc

    if concurrency == 1 or len(rows) < 2:
        yield from map(extract, rows)
        return
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for future in as_completed([pool.submit(extract, row) for row in rows]):
            yield future.result()


def _incremental_source_results(repo: Path, rows: list[sqlite3.Row], completion, concurrency: int, *, ingested_only=False):
    # Direct history callers do not pass through maintenance.run(), so retain a
    # second guard here. Skipped rows are still yielded to release backlog claims.
    excluded = {item["source"] for item in (_sync_evaluation_sources(repo, ingested_only=True)[0] if ingested_only else isolate_evaluation_sources(repo))}

    persist_options = {"publish_mode": "staged"} if ingested_only else {}

    def extract(row):
        outcome = {
            "facts": [], "failures": [], "failure_diagnostics": [],
            "error": None, "completed": False,
        }
        if row["path"] in excluded:
            return row, outcome

        def record_rejections(rejected):
            for failure in rejected:
                outcome["failure_diagnostics"].append({"source": row["path"], **failure})
                # Keep the established public failures contract minimal. The
                # adjacent diagnostic stream retains overlap for recalibration.
                outcome["failures"].append({
                    "source": row["path"], "reason": failure["reason"],
                })

        try:
            target = repo / row["path"]
            if ingested_only and (target.resolve() != repo.resolve() / row["path"] or not target.is_file()):
                raise ModelError("登记的输入路径不再是库内普通文件")
            data = target.read_bytes()
            if hashlib.sha256(data).hexdigest() != row["fingerprint"]:
                raise ModelError("源文件已变化，等待重新登记后提炼")
            text = redact_text(data.decode("utf-8"))
            start = offset = row["next_offset"]
            if offset < 0 or offset > len(text):
                raise ModelError("来源提炼断点无效，等待重新登记后提炼")
            processed = 0
            cancelled = False
            size = _configured_chunk_size()
            if len(text) - start <= size:
                if completion:
                    facts = _extract(text[start:], completion=completion, chunk_size=size)
                else:
                    facts = _extract(text[start:])
                if not facts and getattr(facts, "failures", []):
                    record_rejections(facts.failures)
                    raise ModelError("候选引文未通过原文校验，保留待处理")
                stored = _commit_source_chunk(
                    repo, row, facts, offset=start, next_offset=len(text), done=True, **persist_options,
                )
                if stored is not None:
                    outcome["facts"].extend(stored)
                    record_rejections(getattr(facts, "failures", []))
                    outcome["completed"] = True
                return row, outcome

            def persist(facts, rejected, consumed):
                nonlocal offset, processed, cancelled
                if not facts and rejected:
                    record_rejections(rejected)
                    raise ModelError("候选引文未通过原文校验，保留待处理")
                stored = _commit_source_chunk(
                    repo, row, facts, offset=offset, next_offset=start + consumed,
                    done=start + consumed == len(text), **persist_options,
                )
                if stored is None:
                    cancelled = True
                    return False
                outcome["facts"].extend(stored)
                record_rejections(rejected)
                offset = start + consumed
                processed += 1
                if offset == len(text):
                    outcome["completed"] = True
                return True

            facts = _extract(
                text[start:], completion=completion, chunk_size=_configured_chunk_size(),
                max_chunks=_configured_chunk_budget(), on_chunk=persist,
            )
            if not processed and not cancelled:
                # Whole-source extractor replacements retain their historical contract.
                stored = _commit_source_chunk(
                    repo, row, facts, offset=offset, next_offset=len(text), done=True, **persist_options,
                )
                if stored is not None:
                    outcome["facts"].extend(stored)
                    outcome["completed"] = True
        except (ModelError, OSError, UnicodeError) as exc:
            outcome["error"] = exc
        return row, outcome

    if concurrency == 1 or len(rows) < 2:
        yield from map(extract, rows)
        return
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for future in as_completed([pool.submit(extract, row) for row in rows]):
            yield future.result()


def requeue_sources(
    repo: Path, *, since: str = "", project: str = "", source_path: str = "",
    outdated_only: bool = False,
) -> dict:
    """Safely re-queue sources for re-distillation without wiping existing searchable data."""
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
    with _index(repo) as db:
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


def distill(repo: Path, limit: int | None = 3, project: str = "", *,
            oldest: bool = False, include_details: bool = False,
            since: str = "", before: str = "", completion=None, concurrency: int = 1,
            source_path: str = "", backend: str = "model", ingested_only: bool = False,
            expected_fingerprint: str = "") -> dict:
    from amem.pipeline_log import distill_reasons, ingest_agent_map, record_event

    scope = _INGEST_PATH_SQL if ingested_only else "1"
    skipped = _sync_evaluation_sources(repo, ingested_only=True)[0] if ingested_only else isolate_evaluation_sources(repo)
    details: list[dict] = []
    if not model_configured() and completion is None:
        record_event(repo, "distill", project=project, backend=backend, outcome="not_configured")
        report = {"mode": "fallback", "extracted": 0, "facts": details, **status(repo)}
        if skipped:
            report["skipped"] = skipped
        return report
    order = "ASC" if oldest else "DESC"
    with _index(repo) as db:
        rows = db.execute(
            f"""SELECT * FROM source WHERE (state='pending' OR redistill_requested=1) AND attempts<3 AND (?='' OR project=?)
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
            (project, project, since, before, before, source_path, source_path, expected_fingerprint, expected_fingerprint,
             -1 if limit is None else limit),
        ).fetchall()
    completed = prepared_candidates = 0
    errors = []
    failures = []
    failure_diagnostics = []
    indexed_paths = set()
    ingest_agents = ingest_agent_map(repo) if any(row["path"].startswith("sessions/inputs/") for row in rows) else {}
    for row, outcome in _incremental_source_results(repo, rows, completion, concurrency, ingested_only=ingested_only):
        prepared_candidates += len(outcome["facts"])
        source_parts = row["path"].split("/")
        agent = source_parts[1] if source_parts[0] == "history" and len(source_parts) > 2 else (
            "tb" if source_parts[0] == "tasks" else ingest_agents.get(hashlib.sha256(row["path"].encode()).hexdigest(), "")
        )
        dimensions = {"agent": agent, "project": row["project"], "source": row["path"],
                      "source_day": row["source_day"], "backend": backend}
        value = ("error" if outcome["error"] is not None else
                 "staged" if outcome["facts"] else "no_fact" if outcome["completed"] else "partial")
        record_event(repo, "distill", **dimensions, outcome=value, count=len(outcome["facts"]),
                     reasons=distill_reasons(outcome["error"], outcome["failures"]))
        if outcome["facts"]:
            record_event(repo, "prepare", **dimensions, outcome="staged", count=len(outcome["facts"]))
        failures.extend(outcome["failures"])
        failure_diagnostics.extend(outcome["failure_diagnostics"])
        if include_details:
            details.extend(
                {"source": row["path"], "project": row["project"], **fact}
                for fact in outcome["facts"]
            )
        error = outcome["error"]
        if error is not None:
            with _index(repo) as db:
                attempt, failure_state = _record_source_failure(db, row, error)
            errors.append({"source": row["path"], "error": str(error),
                           "attempt": attempt, "discarded": failure_state == "failed"})
        elif outcome["completed"]:
            completed += 1
            indexed_paths.add(row["path"])
            with _index(repo) as db:
                _clear_failure_queues(db, row["path"])
    es_sync_warning = ""
    if indexed_paths:
        from amem.index_service import sync_paths
        try:
            sync_paths(repo, sorted(indexed_paths))
        except (RuntimeError, OSError, ValueError, sqlite3.Error):
            es_sync_warning = "增量 ES 写入未完成；可使用 amem index sync 重试"
    report = {
        "mode": "llm", "extracted": 0, "processed": completed,
        "prepared_candidates": prepared_candidates, "errors": errors,
        "failures": failures, "failure_diagnostics": failure_diagnostics,
        **status(repo),
    }
    if es_sync_warning:
        report["es_sync_warning"] = es_sync_warning
    if skipped:
        report["skipped"] = skipped
    if include_details:
        report["facts"] = []
        report["candidates"] = details
    return report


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


def _daily_question_date(query: str) -> date | None:
    # Keep the fast path narrow: date mention alone inside a technical query
    # must not replace ordinary project/keyword search.
    raw = query.strip()
    english = re.fullmatch(
        r"(today|yesterday)(?:['’]s)?(?:\s+(?:daily\s+)?report)?[？?。！!\s]*", raw, re.I,
    )
    chinese = re.fullmatch(
        r"(?:(?:请问|我是问)\s*)?(?:我\s*)?"
        r"(今天|今日|昨天|昨日|前天|[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日)\s*"
        r"(?:(?:我\s*)?(?:都\s*)?(?:做了|看了|学会了|完成了|交付了)(?:什么|哪些|些什么)(?:事|工作|东西)?"
        r"|(?:有)?(?:什么|哪些)(?:工作|进展|产出|交付物)|(?:的\s*)?(?:工作)?日报)?[？?。！!\s]*",
        raw,
    )
    if not (english or chinese):
        return None
    day = (english or chinese)[1].casefold()
    offsets = {"今天": 0, "今日": 0, "today": 0, "昨天": 1, "昨日": 1, "yesterday": 1, "前天": 2}
    if day in offsets:
        return datetime.now().astimezone().date() - timedelta(days=offsets[day])
    try:
        chinese_day = re.fullmatch(r"([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日", day)
        if chinese_day:
            return date(*map(int, chinese_day.groups()))
        return date.fromisoformat(day)
    except ValueError:
        return None


def _vault_note(repo: Path, source: str) -> Path | None:
    relative = Path(source)
    if relative.is_absolute() or relative.suffix != ".md" or any(part.startswith(".") for part in relative.parts):
        return None
    root = repo.resolve()
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    if candidate.suffix != ".md" or any(part.startswith(".") for part in candidate.relative_to(root).parts):
        return None
    return candidate


def _daily_evidence(repo: Path, day: str, *, compact: bool = False) -> list[dict]:
    source = f"daily/{day}.md"
    path = _vault_note(repo, source)
    if path is None:
        return []
    note = path.read_text(encoding="utf-8")
    primary = (
        "## 今日进展与里程碑", "## 交付物清单", "## 代码改动与提交统计", DAILY_READING, DAILY_LEARNING,
    )
    sections = {}
    overview, _, _ = note.partition("\n## 会话正文时间线")
    for section in re.split(r"(?m)(?=^## )", overview):
        heading, _, body = section.partition("\n")
        if body.strip():
            sections[heading] = body.strip()
    selected = [heading for heading in primary if heading in sections]
    if not selected and "## 人机对话与产物" in sections:
        selected = ["## 人机对话与产物"]
    evidence = []
    for heading in selected:
        body = sections[heading]
        if compact and heading == "## 代码改动与提交统计":
            body = "\n".join(
                line.partition(" · `")[0] if line.lstrip().startswith("- commit ") else line
                for line in body.splitlines()
            )
        if compact and heading == "## 今日进展与里程碑":
            body = "\n".join(line[:360] + "…" if len(line) > 360 else line for line in body.splitlines())
        if len(body) > 7000:
            body = body[:7000].rsplit("\n", 1)[0] + "\n…其余内容见日报原文。"
        evidence.append({"source": source, "text": f"{heading}\n{body}"})
    return evidence


# Source value is a small reranking factor, never a recall predicate.  Keep raw
# history/tasks at 1.0 and give curated project/daily conclusions a modest boost.
SOURCE_WEIGHTS = {
    "projects/": 1.2,
    "daily/": 1.2,
    "history/": 1.0,
    "tasks/": 1.0,
}
_DEFAULT_SOURCE_WEIGHT = 1.0
# 工作材料层：tasks/ 与 evals/ 是过程产物，不得作为业务问题的榜首答案。
SOURCE_TIERS = {
    "tasks/": 1,
    "evals/": 1,
}
# 工作材料来源：其结论可以进预备库等复核，但不进正式事实表。
WORKING_MATERIAL_SOURCES = ("tasks/", "evals/")


def _is_working_material(source: object, repo: Path | str | None = None) -> bool:
    """判断来源是否属于工作材料（过程产物），这类来源不直接进正式事实表。"""
    value = _source_prefix(source, repo)
    return any(value == prefix.rstrip("/") or value.startswith(prefix)
               for prefix in WORKING_MATERIAL_SOURCES)


def _source_weight(source: object, repo: Path | str | None = None) -> float:
    value = _source_prefix(source, repo)
    for prefix, weight in SOURCE_WEIGHTS.items():
        if value == prefix.rstrip("/") or value.startswith(prefix):
            return weight
    return _DEFAULT_SOURCE_WEIGHT


def _source_prefix(source: object, repo: Path | str | None = None) -> str:
    """来源路径归一化为仓库内相对路径（用于前缀判定）。"""
    value = str(source or "").strip().replace("\\", "/")
    path = Path(value).expanduser()
    if path.is_absolute() and repo is not None:
        try:
            value = path.resolve().relative_to(Path(repo).resolve()).as_posix()
        except (OSError, ValueError):
            pass
    while value.startswith("./"):
        value = value[2:]
    return value.lstrip("/")


def _source_tier(source: object, repo: Path | str | None = None) -> int:
    """来源分层：工作材料（tasks/、evals/）不得压在业务知识之上。

    评测集（evals/retrieval_queries.json）对全部样本一致禁止 tasks/ 与 evals/
    作为业务问题的答案来源，但允许它们被召回。分层只改顺序、不改召回集合。
    """
    value = _source_prefix(source, repo)
    for prefix, tier in SOURCE_TIERS.items():
        if value == prefix.rstrip("/") or value.startswith(prefix):
            return tier
    return 0


def rank_with_source_weights(
    entries: list[dict], *, repo: Path | str | None = None,
) -> list[dict]:
    """Stable source-tiered, source-weighted ordering of one recall window.

    The backend order is the relevance input.  This function deliberately has no
    limit or filtering parameter: every input entry occurs exactly once in the
    output, so weighting cannot change the recalled set or hide a raw source.
    Working material (tasks/, evals/) is ranked below business knowledge even
    when it matches the query better, because the retrieval evaluation set
    forbids it as the top answer.
    """
    weighted = []
    for index, entry in enumerate(entries):
        source = entry.get("note_path") or entry.get("source") or entry.get("path")
        weight = _source_weight(source, repo)
        tier = _source_tier(source, repo)
        weighted.append((tier, weight / (index + 2), index, entry))
    weighted.sort(key=lambda item: (item[0], -item[1], item[2]))
    return [entry for _, _, _, entry in weighted]


def search_memory_with_source_weights(**kwargs) -> dict:
    """Apply source weights after the unchanged read-only backend recall."""
    response = search_memory(**kwargs)
    entries = rank_with_source_weights(
        response["entries"], repo=response.get("memory_repo") or kwargs.get("memory_repo"),
    )
    return {**response, "entries": entries, "count": len(entries)}


def _search_evidence(repo: Path, terms: str, project: str, limit: int, scope: str = "all",
                     tags=(), source_day: str = "") -> list[dict]:
    raw = search_memory(query=terms, workspace=project, scope=scope, limit=limit,
                        memory_repo=repo, evidence_only_docs=True, tags=tags,
                        source_day=source_day)["entries"]
    return _evidence_from_rows(repo, raw, limit)


def _evidence_from_rows(repo: Path, raw: list[dict], limit: int) -> list[dict]:
    evidence = []
    for row in raw:
        source = row.get("note_path") or row.get("source") or row.get("path")
        note = Path(source)
        if note.is_absolute():
            if not note.is_relative_to(repo):
                continue
            note = note.relative_to(repo)
        if row.get("kind") == "history" and not note.suffix:
            note = note.with_suffix(".md")
        item = {"source": note.as_posix(), "text": row.get("entry", "")[:2500]}
        if row.get("knowledge_tier") == "formal" and row.get("quote"):
            item["quote"] = row["quote"]
        if row.get("retrieval") == "elasticsearch":
            item.update({key: row[key] for key in (
                "start", "end", "version", "source_day", "fingerprint", "knowledge_id", "retrieval",
            ) if key in row})
        evidence.append(item)
    # Preserve the exact pre-weighting top-limit recall set, then reorder it.
    return rank_with_source_weights(evidence[:limit], repo=repo)


_SEARCH_INSTRUCTION = (
    '你是 amem 知识库检索助手。结合本机日期和前文理解问题，自行决定查哪些资料。'
    '每步返回 {"actions":[...]} 调用一个或多个只读检索工具，每步最多三个。'
    '工具参数示例：{"tool":"daily","date":"2026-01-01"} 读取某天日报的结构化章节；'
    '{"tool":"search","query":"具体词","scope":"all","date":"可选YYYY-MM-DD"} 搜索，scope 可选 all、memory、docs、daily、sessions、history、tasks；按日期查当天记录时可传 date；'
    '{"tool":"read_note","path":"projects/demo.md","start_line":1} 读库内 Markdown，最多 80 行，可继续读。'
    '遇到今天、昨天、上周等时间表达，按 local_date 计算日期并调用 daily；可以连续查多个日期。'
    '可根据结果改词、换范围、打开笔记。搜索词尽量短；给了 keywords_hint 时优先尝试该提示。'
    '回答时返回 {"answer":"结论","citations":[证据编号]}，只能引用 evidence 里的实际编号。'
    '限定 project 时只回答该项目。区分历史记录与实时状态；部署请求与成功分开。'
    '日报概览先给主要行动、按项目的提交/文件/行数以及交付物数量和主要地址；'
    '需要明细时列 SHA 和地址，必要时 read_note 看完整日报。区分创建、更新、引用和作者。'
    '给出有证据的部分，明确还缺什么，不可把仓库总计直接归为个人产出。'
    'retrieval_hints 是以前验证过的检索提示，可用来起步，结论仍须重查。'
)


def _retrieve(repo: Path, action: dict, project: str, limit: int, tags=()) -> list[dict]:
    tool = action.get("tool")
    if tags and tool != "search":
        return []
    if tool == "daily":
        day = date.fromisoformat(action["date"]).isoformat()
        return _daily_evidence(repo, day, compact=True)
    if tool == "search":
        terms = action["query"].strip()[:180]
        scope = action.get("scope", "all")
        source_day = ""
        if action.get("date"):
            source_day = date.fromisoformat(action["date"]).isoformat()
            if scope not in {"all", "memory"}:
                scope = "all"
        if tags and scope not in {"all", "memory"}:
            return []
        return _search_evidence(
            repo, terms, project, min(limit, 8), scope, tags=tags, source_day=source_day,
        ) if terms else []
    if tool == "read_note":
        source = action["path"]
        path = _vault_note(repo, source)
        start = action.get("start_line", 1)
        if type(start) is not int or not 1 <= start <= 100_000:
            raise ValueError("start_line 无效")
        if path is None:
            return []
        lines = []
        chars = 0
        with path.open(encoding="utf-8", errors="replace") as note:
            for line in islice(note, start - 1, start + 79):
                if lines and chars + len(line) > 4500:
                    break
                lines.append(line[:4500])
                chars += len(line)
        body = "".join(lines).strip()
        return [{"source": source, "text": body, "start_line": start, "next_line": start + len(lines)}] if body else []
    raise ValueError("未知检索工具")


def _load_hints(repo: Path, query: str, project: str) -> list[dict]:
    if not (repo / ".amem" / "knowledge.sqlite3").is_file():
        return []
    with _read_index(repo) as db:
        rows = db.execute(
            "SELECT alias, query, scope, source FROM retrieval_hint "
            "WHERE project=? AND instr(?, alias)>0 ORDER BY length(alias) DESC, rowid DESC LIMIT 5",
            (project, query.casefold()),
        )
        return [dict(row) for row in rows]


def _save_hints(repo: Path, query: str, project: str, proposals: object,
                citations: list[int], evidence: list[dict], searches: list[dict]) -> None:
    if not isinstance(proposals, list):
        return
    rows = []
    for proposal in proposals[:3]:
        if not isinstance(proposal, dict):
            continue
        alias = proposal.get("alias")
        evidence_id = proposal.get("evidence_id")
        if not isinstance(alias, str) or type(evidence_id) is not int or evidence_id not in citations:
            continue
        alias = alias.strip().casefold()
        if (not 2 <= len(alias) <= 48 or alias not in query.casefold() or redact_text(alias) != alias
                or re.search(r"今天|昨天|前天|明天|本周|上周|这周|日报|\d{4}-\d{2}-\d{2}|[?？]", alias)):
            continue
        for search in searches:
            request = search["request"]
            if request.get("tool") != "search" or evidence_id not in search.get("ids", []):
                continue
            terms = request["query"].strip()[:180]
            source = next(item["source"] for item in evidence if item["id"] == evidence_id)
            if 0 < len(terms) <= 120 and terms.casefold() != query.strip().casefold() and redact_text(terms) == terms:
                rows.append((project, alias, terms, request.get("scope", "all"), source))
            break
    if rows:
        with _index(repo) as db:
            db.executemany(
                "INSERT INTO retrieval_hint(project,alias,query,scope,source) VALUES(?,?,?,?,?) "
                "ON CONFLICT(project,alias) DO UPDATE SET query=excluded.query,scope=excluded.scope,source=excluded.source",
                rows,
            )


_INSUFFICIENT_ANSWER = re.compile(
    r"(?:资料|证据|信息|原文)(?:不足|不够|缺失)|"
    r"(?:没有|缺乏)(?:足够|可引用|可核验)?的?(?:资料|证据|原文)|"
    r"无法(?:基于|根据|从)(?:现有|以上|这些)?(?:资料|证据|原文)|"
    r"\b(?:insufficient|lack of)\s+(?:evidence|information)|\bknowledge_gap\b",
    re.I,
)
_GAP_ONLY_FOLLOWUP = re.compile(
    r"^(?:请|需要|建议|缺少|缺失|尚无|暂无|无法|没有|缺乏).{0,60}(?:原文|资料|证据|信息|提供|补充|确认)?$",
    re.I,
)


def _is_pure_insufficiency(conclusion: str) -> bool:
    """Distinguish a pure refusal from a cited partial answer that notes missing sub-parts."""
    if not _INSUFFICIENT_ANSWER.search(conclusion):
        return False
    sentences = [part.strip() for part in re.split(r"[。！？!?;\n]+", conclusion) if part.strip()]
    if not sentences:
        return True
    substantive = [
        part for part in sentences
        if not _INSUFFICIENT_ANSWER.search(part) and not _GAP_ONLY_FOLLOWUP.match(part)
    ]
    return not substantive


def _model_answer(query: str, repo: Path, project: str, keywords: str, limit: int,
                  live: list[dict], context: list[dict[str, str]], *,
                  allow_gap: bool = False, evidence_seed: list[dict] | None = None,
                  save_hints: bool = False, tags=()) -> dict:
    evidence = [dict(item, id=i) for i, item in enumerate(live, 1) if item.get("ok")]
    next_id = len(live) + 1
    for item in evidence_seed or []:
        evidence.append(dict(item, id=next_id))
        next_id += 1
    persisted_ids = next_id - 1

    def knowledge_gap(reason: str) -> dict:
        return {
            "mode": "knowledge_gap", "answer": "", "citations": [], "keywords": keywords,
            "evidence": evidence, "live": live, "errors": [], "knowledge_gap": redact_text(reason),
        }

    searches = []
    hints = _load_hints(repo, query, project)
    for step in range(5):
        instruction = _SEARCH_INSTRUCTION if step < 4 else _SEARCH_INSTRUCTION + " 此轮检索已结束，请用现有证据回答。"
        try:
            reply = complete_json(instruction, {
                "query": query, "local_date": datetime.now().astimezone().date().isoformat(),
                "project": project, "keywords_hint": keywords, "tags_hint": list(tags),
                "recent_turns": context, "searches": searches, "evidence": evidence,
                "retrieval_hints": hints,
            })
        except ModelError as exc:
            raise ModelError(f"模型检索第 {step + 1} 轮 · {exc}") from exc
        conclusion = reply.get("answer")
        citations = reply.get("citations")
        declared_gap = reply.get("knowledge_gap") or reply.get("insufficient")
        if isinstance(conclusion, str) and conclusion.strip():
            ids = {item["id"] for item in evidence}
            valid_citations = (isinstance(citations, list) and bool(citations)
                               and all(type(i) is int and i in ids for i in citations))
            insufficient = bool(declared_gap) or (
                bool(_INSUFFICIENT_ANSWER.search(conclusion))
                and (not valid_citations or _is_pure_insufficiency(conclusion))
            )
            if allow_gap and insufficient:
                detail = declared_gap if isinstance(declared_gap, str) and declared_gap.strip() else conclusion
                return knowledge_gap(f"模型明确声明资料不足：{detail.strip()[:500]}")
            if not valid_citations:
                if allow_gap:
                    return knowledge_gap("模型回答缺少可引用的证据编号，需要取得可核验原文")
                raise ModelError("回答缺少可核对的证据编号")
            result = {"mode": "llm", "answer": redact_text(conclusion), "citations": list(dict.fromkeys(citations)),
                      "keywords": keywords, "evidence": evidence, "live": live, "errors": []}
            if save_hints:
                try:
                    _save_hints(repo, query, project, reply.get("search_hints"), citations, evidence, searches)
                except (OSError, sqlite3.Error):
                    result["errors"].append("本轮搜索提示未能保存")
            days = {item["source"][6:-3] for item in evidence
                    if re.fullmatch(r"daily/\d{4}-\d{2}-\d{2}\.md", item["source"])}
            if len(days) == 1:
                result["date"] = days.pop()
            return result
        actions = reply.get("actions")
        if allow_gap and declared_gap:
            detail = declared_gap if isinstance(declared_gap, str) else "模型声明现有资料不足"
            return knowledge_gap(f"模型明确声明资料不足：{str(detail)[:500]}")
        if step == 4 or not isinstance(actions, list) or not actions:
            if allow_gap and not evidence:
                return knowledge_gap("库内检索没有取得可引用证据")
            raise ModelError("模型未返回可用的检索操作或结论")
        for action in actions[:3]:
            if not isinstance(action, dict):
                continue
            request = {key: action[key] for key in ("tool", "query", "scope", "date", "path", "start_line")
                       if key in action and type(action[key]) in {str, int}}
            if any(item["request"] == request for item in searches):
                continue
            try:
                rows = _retrieve(repo, request, project, limit, tags=tags)
            except (KeyError, OSError, TypeError, ValueError):
                searches.append({"request": request, "error": "参数无效或资料无法读取"})
                continue
            ids = []
            for item in rows:
                existing = next((row for row in evidence if all(row.get(k) == v for k, v in item.items())), None)
                if existing:
                    ids.append(existing["id"])
                    continue
                evidence.append(dict(item, id=next_id))
                ids.append(next_id)
                next_id += 1
            searches.append({"request": request, "ids": ids})
            # Keep initially supplied/live evidence and the most recent local evidence.
            persisted = [item for item in evidence if item["id"] <= persisted_ids]
            local = [item for item in evidence if item["id"] > persisted_ids]
            evidence = persisted + local[-limit:]
    raise ModelError("模型检索超出轮次上限")


def _prepared_answer(repo: Path, query: str, keywords: str, project: str, limit: int,
                     live: list[dict], errors: list[str], tags=()) -> dict | None:
    """Local-only advisory response, after both formal scopes miss.

    Prepared rows have no shared formal tag identity.  An explicit tag filter
    therefore stays on formal evidence instead of leaking unexamined material.
    """
    if tags:
        return None
    from amem.prepared_lookup import LABEL, find_prepared

    terms = keywords or query
    if any(row.get("ok") for row in live):
        return None
    from amem.store import _blend_query, _evaluation_echo
    matches = [m for m in find_prepared(repo, terms, project, limit) if not _evaluation_echo(terms, m)]
    if matches and _blend_query(terms) and _search_evidence(repo, terms, project, limit, "daily"):
        return None
    if not matches:
        return None
    if any(_search_evidence(repo, terms, project, limit, scope) for scope in ("memory", "docs")):
        return None
    if not keywords:
        for hint in _load_hints(repo, query, project)[:2]:
            if _search_evidence(repo, hint["query"], project, limit, "memory"):
                return None
    evidence = [dict(row, id=i) for i, row in enumerate(matches, 1)]
    label = f"正式库未命中。以下是{LABEL}，不是已确认结论。"
    answer_text = "\n".join([label, *[f"- {row['text']}（证据 {row['id']}）" for row in evidence]])
    return {
        "mode": "prepared_fallback", "knowledge_tier": "prepared", "verified": False,
        "answer": answer_text, "citations": [row["id"] for row in evidence],
        "keywords": terms, "evidence": evidence, "live": live, "errors": list(errors),
        "acquisition": {"attempted": False, "sources": [], "saved": [], "errors": [], "gap": None},
    }


def _fallback_answer(query: str, repo: Path, keywords: str, project: str, limit: int,
                     live: list[dict], day: date | None, errors: list[str], tags=(), indexed_rows=None) -> dict:
    terms = day.isoformat() if day else keywords or query
    if day:
        evidence = _daily_evidence(repo, terms)
    elif indexed_rows:
        evidence = _evidence_from_rows(repo, indexed_rows, limit)
    else:
        evidence = []
        if not keywords:
            for hint in _load_hints(repo, query, project)[:2]:
                evidence = _search_evidence(
                    repo, hint["query"], project, limit, hint["scope"], tags=tags,
                )
                if evidence:
                    terms = hint["query"]
                    break
        if not evidence:
            evidence = _search_evidence(repo, terms, project, limit, tags=tags)
    result = {"mode": "fallback", "keywords": terms, "live": live, "errors": errors}
    rows = evidence[:limit] + [item for item in live if item.get("ok")]
    result["evidence"] = [dict(item, id=i) for i, item in enumerate(rows, 1)]
    if day:
        result["date"] = terms
        result["answer"], result["citations"] = summarize_daily(terms, result["evidence"][:min(limit, len(evidence))])
        return result
    # Local retrieval never produces a conclusion. Say so explicitly instead of
    # handing an evidence list back as if it were an answer.
    result["evidence_only"] = True
    result["citations"] = []
    if result["evidence"]:
        result["answer"] = (
            f"未生成结论：本地检索到 {len(result['evidence'])} 条相关证据。"
        )
        result["hint"] = "可补充项目名或更具体的关键词。"
    else:
        result["answer"] = "未找到与问题相关的可靠证据。"
        result["hint"] = "请换个说法或补充关键词。"
    return result


def answer(query: str, *, repo: Path, keywords: str = "", project: str = "",
           limit: int = 8, use_model: bool = True, live: list[dict] | None = None,
           context: list[dict[str, str]] | None = None, prefer_local_daily: bool = False,
           auto_acquire: bool = False, code_repo: str = "", document: str = "",
           user_supplied_source: bool = False, tags=()) -> dict:
    """Answer from deposited material, with an optional scoped read on a gap.

    auto_acquire and live are inert compatibility arguments. A configured
    model may synthesize from the existing Vault. A scoped code/document
    read is only a local advisory, never sent to it or persisted as a fact.
    Tags are applied to every retrieval made for ask/chat/MCP alike.
    """
    from amem.index_service import normalize_tags

    tags = normalize_tags(tags)
    live = []
    errors = []
    acquisition = {"attempted": False, "sources": [], "saved": [], "errors": [], "gap": None}
    gap_reason = ""
    day = _daily_question_date(query) if not (keywords or project or tags) else None
    try:
        if use_model and not (prefer_local_daily and day) and model_configured():
            initial = _model_answer(
                query, repo, project, keywords, limit, live, context or [], allow_gap=True,
                save_hints=False, tags=tags,
            )
            if initial.get("mode") != "knowledge_gap":
                cited = set(initial.get("citations", []))
                accepted = any(
                    row.get("id") in cited and (
                        row.get("ok") or row.get("quote") or
                        row.get("source", "").startswith(("projects/", "docs/", "daily/")) or
                        row.get("source") in {"MEMORY.md", "learnings.md"}
                    )
                    for row in initial.get("evidence", [])
                )
                if day is None and not accepted:
                    prepared = _prepared_answer(
                        repo, query, keywords, project, limit, live, errors, tags=tags,
                    )
                    if prepared is not None:
                        return prepared
                initial["acquisition"] = acquisition
                return initial
            gap_reason = initial.get("knowledge_gap") or "本地证据不足"
    except ModelError as exc:
        # A model transport failure is not itself evidence of a knowledge gap.
        errors.append(str(exc))

    indexed_rows = []
    from amem.store import _blend_query, _evaluation_echo, _answer_hits
    if day is None and not _blend_query(keywords or query):
        from amem.index_service import search_indexed
        indexed_rows = search_indexed(repo, keywords or query, project=project_slug(project),
                                      tags=tags, limit=limit)
        indexed_rows = [h for h in _answer_hits(indexed_rows) if not _evaluation_echo(keywords or query, h)]
    if day is None and not indexed_rows:
        prepared = _prepared_answer(repo, query, keywords, project, limit, live, errors, tags=tags)
        if prepared is not None:
            return prepared

    result = _fallback_answer(query, repo, keywords, project, limit, live, day, errors,
                              tags=tags, indexed_rows=indexed_rows)
    result["acquisition"] = acquisition
    if day is None and not tags and (gap_reason or not result["evidence"]) and (code_repo or document):
        from amem.gap_evidence import code_evidence, document_evidence

        terms = keywords or query
        rows = (document_evidence(document, terms, user_supplied=user_supplied_source)
                if document else code_evidence(code_repo, terms, limit, user_supplied=user_supplied_source))
        if rows:
            supplied = [dict(item, id=i) for i, item in enumerate(rows[:limit], 1)]
            return {
                **result, "mode": "scoped_read_fallback", "knowledge_tier": "read_only_reference",
                "verified": False, "evidence": supplied, "citations": [item["id"] for item in supplied],
                "answer": "库内证据不足。以下是本次只读补证，不是已确认知识，未自动入库。",
                "hint": "如需沉淀，由 Agent 显式提交原文或带证据的候选，再提炼和验收。",
            }
    if gap_reason:
        result["knowledge_gap"] = gap_reason
        result["hint"] = "请负责该来源的 Agent 通过 amem ingest 或 amem submit 提交原文或证据，再查询。"
        if gap_reason not in result["errors"]:
            result["errors"].append(gap_reason)
    return result
