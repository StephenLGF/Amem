"""Run an incremental local archive sync and publish its last successful checkpoint."""

from __future__ import annotations

import fcntl
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

import amem.feishu
from amem.history import sync_history
from amem.store import atomic_write_text


def _sync_since(state: Path, today: date) -> str:
    recent = today - timedelta(days=1)
    try:
        previous = json.loads(state.read_text(encoding="utf-8"))
        last_success = date.fromisoformat(previous["last_success_day"])
    except (OSError, ValueError, KeyError, TypeError):
        last_success = recent
    return min(last_success, recent).isoformat()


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
        since = _sync_since(state, started.date())
        result = sync_history(since=since)
        feishu_summary: dict[str, object] | None = None
        if os.environ.get("AMEM_FEISHU_SYNC", "").strip() != "0":
            try:
                feishu_result = amem.feishu.sync_feishu_chats()
                feishu_summary = {
                    "chats_scanned": feishu_result.get("chats_scanned", 0),
                    "messages_scanned": feishu_result.get("messages_scanned", 0),
                    "signals_matched": feishu_result.get("signals_matched", 0),
                    "docs_added_count": feishu_result.get("docs_added_count", 0),
                    "errors_count": (
                        feishu_result["errors_count"]
                        if "errors_count" in feishu_result
                        else len(feishu_result.get("errors") or [])
                    ),
                }
            except Exception as exc:
                feishu_summary = {"error": str(exc)}
        completed = datetime.now().astimezone()
        summary: dict[str, object] = {
            "last_success": completed.isoformat(timespec="seconds"),
            "last_success_day": started.date().isoformat(),
            "since": since,
            "sources": result["counts"],
            "tb_transcripts": result["tb_transcripts"],
            "daily_notes": len(result["days_updated"]),
            "dsh_decoder": zstandard.__version__,
        }
        if feishu_summary is not None:
            summary["feishu_sync"] = feishu_summary
        from amem.store import resolve_memory_repo
        if os.environ.get("AMEM_LLM_AUTO") == "1":
            from amem.knowledge import distill
            summary["model_processing"] = distill(resolve_memory_repo(), limit=2)
        summary["queued_for_extraction"] = result["queued_for_extraction"]
        atomic_write_text(state, json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
