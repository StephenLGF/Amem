"""Read-only health reporting for archive sync and knowledge maintenance."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any


def _read_state(path: Path) -> dict[str, Any]:
    """Read a state object without exposing parsing or filesystem errors."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _error_count(value: Any) -> int | None:
    return len(value) if isinstance(value, list) else None


def _pending_counts(repo: Path, daily_since: str | None) -> tuple[int | None, int | None]:
    """Query current pending counts, never creating or migrating the index."""
    if daily_since is None:
        return None, None
    database = repo / ".amem" / "knowledge.sqlite3"
    if not database.is_file():
        return None, None
    try:
        # A URI is required so mode=ro cannot create a missing database.
        uri = database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            row = connection.execute(
                """
                SELECT count(CASE WHEN source_day>=? THEN 1 END),
                       count(CASE WHEN source_day<? THEN 1 END)
                FROM source WHERE state='pending'
                """,
                (daily_since, daily_since),
            ).fetchone()
        return (int(row[0]), int(row[1])) if row is not None else (None, None)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        # Old, partial, corrupt, or unreadable indexes have no live counts.
        return None, None


def read_status(memory_repo: Path) -> dict[str, dict[str, str | int | None]]:
    """Return only the public status fields; do not initialize any storage."""
    cache = Path.home() / "Library" / "Application Support" / "amem"
    archive = _read_state(cache / "archive-sync.json")
    maintenance = _read_state(cache / "knowledge-maintenance.json")
    daily_since = _text(maintenance.get("daily_since"))
    daily_pending, historical_pending = _pending_counts(memory_repo, daily_since)
    return {
        "archive": {
            "last_success": _text(archive.get("last_success")),
            "cleanup_backend": _text(archive.get("cleanup_backend")),
        },
        "extraction": {
            "distill_backend": _text(maintenance.get("distill_backend")),
            "daily_pending": daily_pending,
            "historical_pending": historical_pending,
            "error_count": _error_count(maintenance.get("errors")),
        },
    }
