"""Run an incremental local archive sync and publish its last successful checkpoint."""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path

import amem.feishu
from amem.history import sync_history
from amem.store import atomic_write_text
from amem.tb_distill import run_cleanup_tasks, tb_task_pool

# Only stable, non-sensitive classifications are written to the state file.
# Exception messages, paths, tokens and raw remote payloads must stay out of it.
_SAFE_ERROR_LABELS = {
    "TimeoutError": "timeout",
    "PermissionError": "permission_denied",
    "FileNotFoundError": "not_found",
    "ValueError": "invalid_input",
    "ModelError": "model_error",
    "ConnectionError": "connection_error",
    "ConnectionResetError": "connection_error",
}


def _read_state(state: Path) -> dict:
    try:
        value = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _sync_since(state: Path, today: date) -> str:
    recent = today - timedelta(days=1)
    previous = _read_state(state)
    try:
        last_success = date.fromisoformat(previous["last_success_day"])
    except (ValueError, KeyError, TypeError):
        last_success = recent
    return min(last_success, recent).isoformat()


def _safe_error_label(exc: BaseException, default: str) -> str:
    name = type(exc).__name__
    if name in _SAFE_ERROR_LABELS:
        return _SAFE_ERROR_LABELS[name]
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    if isinstance(exc, FileNotFoundError):
        return "not_found"
    return default


def _safe_feishu_error_label(value: object) -> str:
    """Map a Feishu runner/model error to a category without keeping the text."""
    text = str(value or "").lower()
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if "429" in text or "rate limit" in text:
        return "rate_limited"
    if "401" in text or "403" in text or "permission" in text or "forbidden" in text:
        return "authentication"
    if "5xx" in text or "server error" in text or "503" in text or "502" in text:
        return "remote_error"
    return "feishu_chat_error"


def _sync_feishu(options: dict) -> dict | None:
    if os.environ.get("AMEM_FEISHU_SYNC", "").strip() == "0":
        return None
    try:
        result = amem.feishu.sync_feishu_chats(**options)
        raw_errors = result.get("errors") or []
        errors_count = result.get("errors_count", len(raw_errors))
        categories = sorted({_safe_feishu_error_label(item.get("error")) for item in raw_errors if isinstance(item, dict)})
        summary = {
            "status": "partial" if errors_count else "success",
            "chats_scanned": result.get("chats_scanned", 0),
            "messages_scanned": result.get("messages_scanned", 0),
            "signals_matched": result.get("signals_matched", 0),
            "docs_added_count": result.get("docs_added_count", 0),
            "errors_count": errors_count,
        }
        if categories:
            summary["error_categories"] = categories
        return summary
    except Exception as exc:
        # Keep the Feishu state/cursor untouched; report only a safe category.
        return {
            "status": "failed",
            "errors_count": 0,
            "error": _safe_error_label(exc, "feishu_sync_failed"),
        }


def _failure_summary(previous: dict, since: str, exc: BaseException) -> dict:
    summary: dict[str, object] = {}
    for key in ("last_success", "last_success_day"):
        if key in previous:
            summary[key] = previous[key]
    summary["since"] = since
    summary["last_attempt"] = datetime.now().astimezone().isoformat(timespec="seconds")
    summary["last_attempt_status"] = "failed"
    summary["last_error"] = _safe_error_label(exc, "archive_sync_failed")
    return summary


def _partial_summary(summary: dict, previous: dict) -> dict:
    """Keep the last full success checkpoint when Feishu only partly completed."""
    for key in ("last_success", "last_success_day"):
        if key in previous:
            summary[key] = previous[key]
        else:
            summary.pop(key, None)
    summary["last_attempt_status"] = "partial"
    summary["last_error"] = "feishu_partial"
    return summary


def main() -> None:
    import zstandard  # Fail visibly if this runtime cannot decode DSH transcripts.

    cache = Path.home() / "Library" / "Application Support" / "amem"
    cache.mkdir(parents=True, exist_ok=True)
    state = cache / "archive-sync.json"
    with (cache / "archive-sync.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        started = datetime.now().astimezone()
        previous = _read_state(state)
        since = _sync_since(state, started.date())
        try:
            use_tb = os.environ.get("AMEM_CLEANUP_BACKEND") == "tb"
            with tb_task_pool(3) if use_tb else nullcontext() as submit:
                cleanup = {"cleanup": partial(run_cleanup_tasks, submit)} if submit else {}
                result = sync_history(since=since, **cleanup)
                feishu_summary = _sync_feishu(cleanup)
            completed = datetime.now().astimezone()
            summary: dict[str, object] = {
                "last_success": completed.isoformat(timespec="seconds"),
                "last_success_day": started.date().isoformat(),
                "since": since,
                "sources": result["counts"],
                "cleanup_backend": "tb" if use_tb else "local",
                "tb_transcripts": result["tb_transcripts"],
                "daily_notes": len(result["days_updated"]),
                "dsh_decoder": zstandard.__version__,
                "last_attempt": completed.isoformat(timespec="seconds"),
                "last_attempt_status": "success",
            }
            if feishu_summary is not None:
                summary["feishu_sync"] = feishu_summary
            from amem.store import resolve_memory_repo
            if os.environ.get("AMEM_LLM_AUTO") == "1":
                from amem.knowledge import distill
                summary["model_processing"] = distill(resolve_memory_repo(), limit=2)
            summary["queued_for_extraction"] = result["queued_for_extraction"]
            if feishu_summary is not None and feishu_summary.get("status") != "success":
                summary = _partial_summary(summary, previous)
        except Exception as exc:
            # A failed run must never destroy the previous successful checkpoint.
            failure = _failure_summary(previous, since, exc)
            atomic_write_text(state, json.dumps(failure, ensure_ascii=False, indent=2) + "\n")
            raise
        atomic_write_text(state, json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
