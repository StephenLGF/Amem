"""Privacy-preserving, cross-entry retrieval usage counters.

Each row records only the local date, entry point, and number of returned
matches.  Queries, answers, source excerpts, projects, workspaces, and paths
are deliberately never accepted or persisted here.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from amem.query_history import _history_db

ENTRY_CLI_SEARCH = "cli.search"
ENTRY_CLI_ASK = "cli.ask"
ENTRY_MCP_SEARCH = "mcp.memory_search"
ENTRY_MCP_QUERY = "mcp.memory_query"
ENTRY_CHAT = "chat"

ENTRYPOINTS = (
    ENTRY_CLI_SEARCH,
    ENTRY_CLI_ASK,
    ENTRY_MCP_SEARCH,
    ENTRY_MCP_QUERY,
    ENTRY_CHAT,
)

_NO_HISTORY = {"1", "true", "yes", "on"}
_MAX_HITS = 10_000
_KEEP_DAYS = 90
_TABLE_SQL = """CREATE TABLE IF NOT EXISTS usage_metrics (
    id INTEGER PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    recorded_day TEXT NOT NULL,
    entrypoint TEXT NOT NULL,
    hits INTEGER NOT NULL
)"""
_INDEX_SQL = """CREATE INDEX IF NOT EXISTS usage_metrics_day_entry
ON usage_metrics(recorded_day, entrypoint)"""


def _hit_count(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        count = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(count, _MAX_HITS))


def record(repo: Path | str, *, entrypoint: str, hits: object = 0,
           disabled: bool = False) -> None:
    """Best-effort recording of one successful top-level retrieval call.

    This function has no return value and intentionally swallows storage
    failures: usage accounting must never change a search or answer result.
    """
    if disabled or os.environ.get("AMEM_NO_SEARCH_HISTORY", "").strip().casefold() in _NO_HISTORY:
        return
    if entrypoint not in ENTRYPOINTS:
        return
    try:
        instant = datetime.now().astimezone()
        cutoff = (instant.date() - timedelta(days=_KEEP_DAYS)).isoformat()
        with _history_db(repo, write=True) as db:
            # Keep schema creation, insertion, and bounded retention atomic.
            db.execute("BEGIN IMMEDIATE")
            db.execute(_TABLE_SQL)
            db.execute(_INDEX_SQL)
            db.execute(
                "INSERT INTO usage_metrics(recorded_at,recorded_day,entrypoint,hits) VALUES (?,?,?,?)",
                (instant.isoformat(timespec="seconds"), instant.date().isoformat(),
                 entrypoint, _hit_count(hits)),
            )
            db.execute("DELETE FROM usage_metrics WHERE recorded_day < ?", (cutoff,))
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        return


def _zero_entrypoints() -> dict[str, dict[str, int]]:
    return {
        entrypoint: {"calls": 0, "hits": 0, "calls_with_hits": 0}
        for entrypoint in ENTRYPOINTS
    }


def _empty_usage(start, days: int) -> dict[str, Any]:
    daily = []
    for offset in range(days):
        day = (start + timedelta(days=offset)).isoformat()
        daily.append({
            "date": day,
            "calls": 0,
            "hits": 0,
            "calls_with_hits": 0,
        })
    return {
        "days": days,
        "start_date": start.isoformat(),
        "end_date": (start + timedelta(days=days - 1)).isoformat(),
        "total_calls": 0,
        "total_hits": 0,
        "calls_with_hits": 0,
        "by_entrypoint": _zero_entrypoints(),
        "daily": daily,
    }


def _aggregate_number(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(number, 1_000_000_000))


def usage(repo: Path | str, *, days: int = 7) -> dict[str, Any] | None:
    """Return a privacy-safe aggregate for the most recent ``days`` days.

    ``None`` means that no usage table has been created yet or that private
    storage is unavailable.  Reading is strictly read-only and never creates
    files, initializes a Vault index, or exposes call/query details.
    """
    if type(days) is not int or not 1 <= days <= 31:
        raise ValueError("days 取值 1–31")
    today = datetime.now().astimezone().date()
    start = today - timedelta(days=days - 1)
    result = _empty_usage(start, days)
    daily = {row["date"]: row for row in result["daily"]}
    try:
        with _history_db(repo, write=False) as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_metrics'"
            ).fetchone()
            if exists is None:
                return None
            rows = db.execute(
                """
                SELECT recorded_day, entrypoint, count(*),
                       coalesce(sum(hits), 0),
                       count(CASE WHEN hits > 0 THEN 1 END)
                FROM usage_metrics
                WHERE recorded_day BETWEEN ? AND ?
                GROUP BY recorded_day, entrypoint
                ORDER BY recorded_day, entrypoint
                """,
                (start.isoformat(), today.isoformat()),
            ).fetchall()
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        return None

    for day_value, entrypoint, calls_value, hits_value, matched_value in rows:
        if not isinstance(day_value, str) or entrypoint not in ENTRYPOINTS:
            continue
        day = daily.get(day_value)
        if day is None:
            continue
        calls = _aggregate_number(calls_value)
        hits = _aggregate_number(hits_value)
        matched = min(_aggregate_number(matched_value), calls)
        entry = result["by_entrypoint"][entrypoint]
        entry["calls"] += calls
        entry["hits"] += hits
        entry["calls_with_hits"] += matched
        day["calls"] += calls
        day["hits"] += hits
        day["calls_with_hits"] += matched
        result["total_calls"] += calls
        result["total_hits"] += hits
        result["calls_with_hits"] += matched
    return result
