"""Private, bounded history for explicit CLI searches; never a retrieval source."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from amem.redact import redact_text

_SCOPES = {"all", "docs", "memory", "daily", "sessions", "history", "tasks"}
_KEEP = 500
_MAX_QUERY = 400
_MAX_QUERY_INPUT = 8192
_NO_HISTORY = {"1", "true", "yes", "on"}
_PROJECT = re.compile(r"[\w][\w.-]{0,79}\Z")
_CREDENTIAL = re.compile(
    r"""(?ix)["']?(?:(?<![\w-])(?:password|passwd|pwd|secret|client[_-]secret|
    secret[_-]key|token|access[_-]token|refresh[_-]token|(?:x-)?api[_-]?key|
    access[_-]key|private[_-]key|authorization|cookie|credentials|session[_-]id)|密码|口令|密钥|凭据|令牌|凭证)
    ["']?\s*[:：=＝]\s*(?:"(?:\\.|[^"\\])*"?|'(?:\\.|[^'\\])*'?|[^\s,;}\]]+)"""
)
# Omit the whole query for apparent paths/links: a pathname can contain spaces
# and leak a second component after even careful token-level redaction.
_PATH_OR_URL = re.compile(
    r"(?i)[a-z][a-z0-9+.-]{1,24}://|(?:^|[\s=\"'(<])(?:[a-z]:[\\/]|~[\\/]|\.{1,2}[\\/]|/[^/\s])"
    r"|(?:^|[\s=\"'(<])[\w.-]+[\\/][\w.~-]+"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]+")
_SCHEMA = """CREATE TABLE IF NOT EXISTS query_history (
    id INTEGER PRIMARY KEY, recorded_at TEXT NOT NULL, command TEXT NOT NULL,
    query TEXT NOT NULL, project TEXT NOT NULL, scope TEXT NOT NULL, hits INTEGER NOT NULL
)"""


def _project(value: str) -> str:
    value = str(value or "").strip()
    return value if _PROJECT.fullmatch(value) and redact_text(value) == value else ""


def _query(value: str) -> str:
    value = str(value or "")
    if not value.strip() or len(value) > _MAX_QUERY_INPUT:
        return ""
    value = redact_text(_CREDENTIAL.sub("[REDACTED]", value))
    if _PATH_OR_URL.search(value):
        return "[已隐藏含路径或链接的查询]"
    return " ".join(_CONTROL.sub(" ", value).split())[:_MAX_QUERY]


def _private(info: os.stat_result, *, directory: bool) -> bool:
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    return (kind(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600)
            and (directory or info.st_nlink == 1))


@contextmanager
def _history_db(repo: Path | str, *, write: bool):
    # Keep this outside the Vault/Git tree; there is no checkout, backup or
    # indexing rule that needs to know about it.
    directory = Path.home().resolve() / ".amem-query-history"
    vault = Path(repo).resolve()
    if directory.is_relative_to(vault):
        raise ValueError("query history location overlaps the Vault")
    if write:
        directory.mkdir(mode=0o700, exist_ok=True)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    directory_fd = os.open(directory, flags | os.O_DIRECTORY)
    try:
        if not _private(os.fstat(directory_fd), directory=True):
            raise ValueError("unsafe query history directory")
        name = hashlib.sha256(os.fsencode(vault)).hexdigest() + ".sqlite3"
        file_flags = (flags & ~os.O_ACCMODE) | os.O_RDWR | os.O_CREAT if write else flags
        # Concurrent first opens on macOS can return ENOENT even with O_CREAT.
        # Retry only that race, anchored to the same checked directory.
        for attempt in range(3):
            try:
                file_fd = os.open(name, file_flags, 0o600, dir_fd=directory_fd)
                break
            except FileNotFoundError:
                if not write or attempt == 2:
                    raise
                import time
                time.sleep(0.01)
        try:
            if not _private(os.fstat(file_fd), directory=False):
                raise ValueError("unsafe query history database")
            uri = (directory / name).as_uri() + ("?mode=rw" if write else "?mode=ro")
            db = sqlite3.connect(uri, uri=True, timeout=0.55)
            try:
                if write:
                    with db:
                        yield db
                else:
                    yield db
            finally:
                db.close()
        finally:
            os.close(file_fd)
    finally:
        os.close(directory_fd)


def record(repo: Path | str, *, command: str, query: str, project: str = "",
           scope: str = "all", hits: int = 0, disabled: bool = False) -> None:
    """Best-effort recording of one successful top-level CLI invocation."""
    if disabled or os.environ.get("AMEM_NO_SEARCH_HISTORY", "").strip().casefold() in _NO_HISTORY:
        return
    try:
        safe_query = _query(query)
        if not safe_query or command not in {"search", "ask"} or scope not in _SCOPES:
            return
        with _history_db(repo, write=True) as db:
            # Serialize first-use schema creation and retention with the insert.
            db.execute("BEGIN IMMEDIATE")
            db.execute(_SCHEMA)
            db.execute(
                "INSERT INTO query_history(recorded_at,command,query,project,scope,hits) VALUES (?,?,?,?,?,?)",
                (datetime.now().astimezone().isoformat(timespec="seconds"), command, safe_query,
                 _project(project), scope, max(0, min(int(hits), 10_000))),
            )
            db.execute(
                "DELETE FROM query_history WHERE id <= "
                "(SELECT id FROM query_history ORDER BY id DESC LIMIT 1 OFFSET ?)", (_KEEP,),
            )
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
        # Logging must not change whether a search succeeded or emit private data.
        return


def list_history(repo: Path | str, *, project: str = "", limit: int = 15) -> dict[str, Any]:
    """Read retained history; never create a DB, run a search or call a model."""
    if not 1 <= limit <= 200:
        raise ValueError("limit 取值 1–200")
    project = str(project or "").strip()
    if project and _project(project) != project:
        raise ValueError("project 须为项目短名，不支持路径")
    entries = []
    available = True
    try:
        with _history_db(repo, write=False) as db:
            arguments = (project, limit) if project else (limit,)
            clause = "WHERE project=? " if project else ""
            rows = db.execute(
                "SELECT recorded_at, command, query, project, scope, hits FROM query_history "
                + clause + "ORDER BY id DESC LIMIT ?", arguments,
            )
            for recorded_at, command, query, group, scope, hits in rows:
                if (not isinstance(recorded_at, str) or len(recorded_at) > 35
                        or command not in {"search", "ask"} or scope not in _SCOPES
                        or not isinstance(query, str) or not isinstance(group, str)
                        or type(hits) is not int or not 0 <= hits <= 10_000):
                    continue
                try:
                    instant = datetime.fromisoformat(recorded_at)
                except ValueError:
                    continue
                if instant.tzinfo is None:
                    continue
                entries.append({
                    "recorded_at": instant.isoformat(timespec="seconds"),
                    "date": instant.date().isoformat(),
                    "command": command, "query": _query(query), "project": _project(group),
                    "scope": scope, "hits": hits,
                })
    except FileNotFoundError:
        # No prior successful searches (or recording has been disabled).
        pass
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
        available = False
    return {"count": len(entries), "entries": entries, "available": available}


def usage(repo: Path | str) -> dict | None:
    """Count retained CLI calls, without reading or returning the queries."""
    from datetime import timedelta

    start = (datetime.now().astimezone().date() - timedelta(days=6)).isoformat()
    try:
        with _history_db(repo, write=False) as db:
            total, matched = db.execute(
                "SELECT count(*), count(CASE WHEN hits>0 THEN 1 END) FROM query_history "
                "WHERE substr(recorded_at,1,10) BETWEEN ? AND ?",
                (start, datetime.now().astimezone().date().isoformat()),
            ).fetchone()
    except FileNotFoundError:
        total = matched = 0
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
        return None
    return {"queries": total, "with_hits": matched}
