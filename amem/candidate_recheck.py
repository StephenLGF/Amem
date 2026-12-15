"""Batch exams, fresh re-exams, and explicitly scheduled candidate rechecks.

No function in this module promotes by default.  A re-exam always goes through
``run_exam`` so the current Vault source and all three independent model phases
are checked again.  Only a definitive failure (rather than a temporary model
failure) withdraws the one fact bound to that candidate through the audited
publication API.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from amem.candidate_exam import (
    CandidateExamError,
    EXAMINABLE_STATUSES,
    _RECEIPT_COLUMNS,
    _candidate,
    _inspect_candidate,
    _source_row,
    _table_exists,
    list_candidates,
    run_exam,
    valid_receipt,
)
from amem.candidate_publish import promote_candidate, revoke_candidate_fact
from amem.candidate_stage import AWAITING_EXAM
from amem.knowledge import _index, _read_index
from amem.redact import redact_text

DEFAULT_BATCH_LIMIT = 3
MAX_BATCH_LIMIT = 30
DEFAULT_RECHECK_INTERVAL = 24 * 60 * 60
MAX_RECHECK_INTERVAL = 366 * 24 * 60 * 60

_SCHEDULE_SCHEMA = """
CREATE TABLE IF NOT EXISTS candidate_recheck_schedule (
    candidate_id TEXT PRIMARY KEY,
    interval_seconds INTEGER NOT NULL CHECK(interval_seconds > 0),
    next_due_at REAL NOT NULL,
    last_receipt_id INTEGER,
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
    updated_at TEXT NOT NULL
)
"""


class CandidateRecheckError(CandidateExamError):
    """An invalid recheck, batch, or recheck-schedule request."""


def _root(repo: Path) -> Path:
    root = Path(repo).expanduser().resolve()
    if not root.is_dir() or not (root / ".amem" / "knowledge.sqlite3").is_file():
        raise CandidateRecheckError("未找到预备候选 SQLite 索引")
    return root


def _identifier(candidate_id: str) -> str:
    if not isinstance(candidate_id, str) or not candidate_id.strip() or candidate_id != candidate_id.strip():
        raise CandidateRecheckError("candidate_id 必须是非空字符串")
    return candidate_id


def _limit(value: int, maximum: int = MAX_BATCH_LIMIT, *, allow_zero: bool = False) -> int:
    low = 0 if allow_zero else 1
    if type(value) is not int or not low <= value <= maximum:
        raise CandidateRecheckError(f"limit 必须是 {low}–{maximum} 的整数")
    return value


def _timestamp(value=None) -> float:
    if value is None:
        return time.time()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise CandidateRecheckError("now datetime 必须包含时区")
        result = value.timestamp()
    elif type(value) in {int, float}:
        result = float(value)
    else:
        raise CandidateRecheckError("now 必须是 UNIX 时间或带时区的 datetime")
    if not math.isfinite(result) or result < 0:
        raise CandidateRecheckError("now 时间无效")
    return result


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def _row(row) -> dict:
    return {key: row[key] for key in row.keys()} if not isinstance(row, dict) else dict(row)


def _audit_json(value):
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _publication_state(repo: Path, candidate_id: str) -> Optional[str]:
    if not (repo / ".amem" / "knowledge.sqlite3").is_file():
        return None
    with _read_index(repo) as db:
        if not _table_exists(db, "candidate_publication"):
            return None
        row = db.execute(
            "SELECT state FROM candidate_publication WHERE candidate_id=?", (candidate_id,)
        ).fetchone()
        return row["state"] if row is not None else None


def _temporary_model_failure(exam: dict) -> bool:
    """A missing/malformed model response is not evidence against the fact."""
    reason = exam.get("reason")
    if not isinstance(reason, str):
        return False
    return bool(
        reason.endswith("_timeout")
        or reason.endswith("_model_error")
        or (reason.startswith("invalid_") and reason.endswith("_response"))
    )


def _recheck_once(repo: Path, candidate_id: str, *, project: str = "", completion=None,
                  operator: str = "local-recheck") -> dict:
    root = _root(repo)
    _identifier(candidate_id)
    before = _publication_state(root, candidate_id)
    # This fresh call, never an earlier receipt or a caller-provided verdict, is
    # the sole source of the new pass/fail outcome.
    exam = run_exam(root, candidate_id, project=project, completion=completion)
    if "evolution" in exam:
        return {**exam, "ok": False, "recheck_outcome": "pending_review",
                "publication_after": before, "isolated": False}
    temporary = not exam["passed"] and _temporary_model_failure(exam)
    isolation_required = not exam["passed"] and not temporary
    revocation = None
    if isolation_required and _publication_state(root, candidate_id) == "published":
        revocation = revoke_candidate_fact(
            root,
            candidate_id,
            project=project,
            operator=operator,
            reason=("reexam_" + str(exam["reason"]))[:300],
        )
    after = _publication_state(root, candidate_id)
    fact_isolated = after != "published"
    if exam["passed"]:
        recheck_outcome = "passed"
    elif temporary:
        recheck_outcome = "pending_review"
    elif fact_isolated:
        recheck_outcome = "quarantined"
    else:
        recheck_outcome = "quarantine_failed"
    result = {
        "ok": bool(exam["passed"]),
        "candidate_id": candidate_id,
        "receipt_id": exam["receipt_id"],
        "outcome": exam["outcome"],
        "recheck_outcome": recheck_outcome,
        "passed": bool(exam["passed"]),
        "reason": exam["reason"],
        "review_pending": not exam["passed"],
        "review_reason": None if exam["passed"] else exam["reason"],
        "temporary_model_failure": temporary,
        "isolation_required": isolation_required,
        "isolated": bool(isolation_required and fact_isolated),
        "fact_isolated": fact_isolated,
        "fact_deleted": bool(revocation and revocation.get("fact_deleted")),
        "audit_id": revocation.get("audit_id") if revocation else None,
        "isolation_reason": revocation.get("reason") if revocation else None,
        "publication_before": before,
        "publication_after": after,
        "promoted": False,
        "formal_written": False,
        "exam": exam,
        "revocation": revocation,
    }
    return result


def _schedule_row(repo: Path, candidate_id: str) -> Optional[dict]:
    if not (repo / ".amem" / "knowledge.sqlite3").is_file():
        return None
    with _read_index(repo) as db:
        if not _table_exists(db, "candidate_recheck_schedule"):
            return None
        row = db.execute(
            "SELECT * FROM candidate_recheck_schedule WHERE candidate_id=?", (candidate_id,)
        ).fetchone()
        return _row(row) if row is not None else None


def schedule_recheck(repo: Path, candidate_id: str, *, interval_seconds: int = DEFAULT_RECHECK_INTERVAL,
                     enabled: bool = True, now=None) -> dict:
    """Opt one already-examined candidate into (or out of) periodic rechecks.

    Enabling requires an existing exam receipt and an examinable distill
    candidate.  Thus enabling a maintenance worker can never enroll or sweep an
    arbitrary old source history on its own.
    """
    root = _root(repo)
    _identifier(candidate_id)
    if type(enabled) is not bool:
        raise CandidateRecheckError("enabled 必须是布尔值")
    timestamp = _timestamp(now)
    if (type(interval_seconds) is not int
            or not 1 <= interval_seconds <= MAX_RECHECK_INTERVAL):
        raise CandidateRecheckError(
            f"interval_seconds 必须是 1–{MAX_RECHECK_INTERVAL} 的整数"
        )
    with _index(root) as db:
        db.execute(_SCHEDULE_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        candidate = _candidate(db, candidate_id)
        if candidate is None:
            raise CandidateRecheckError("候选不存在")
        previous = db.execute(
            "SELECT * FROM candidate_recheck_schedule WHERE candidate_id=?", (candidate_id,)
        ).fetchone()
        latest = db.execute(
            "SELECT id FROM candidate_exam_receipt WHERE candidate_id=? ORDER BY id DESC LIMIT 1",
            (candidate_id,),
        ).fetchone() if _table_exists(db, "candidate_exam_receipt") else None
        if enabled:
            if candidate["origin"] != "distill" or candidate["status"] not in EXAMINABLE_STATUSES:
                raise CandidateRecheckError("只有可考试的提炼候选可以加入按期复考")
            if latest is None:
                raise CandidateRecheckError("加入按期复考前至少需要一次显式考试回执")
            interval = interval_seconds
            receipt_id = int(latest["id"])
            next_due = timestamp + interval
        else:
            interval = (int(previous["interval_seconds"]) if previous is not None
                        else interval_seconds if type(interval_seconds) is int else DEFAULT_RECHECK_INTERVAL)
            receipt_id = int(previous["last_receipt_id"]) if (
                previous is not None and previous["last_receipt_id"] is not None
            ) else (int(latest["id"]) if latest is not None else None)
            next_due = float(previous["next_due_at"]) if previous is not None else timestamp
        values = (
            candidate_id, interval, next_due, receipt_id, int(enabled), _iso(timestamp),
        )
        db.execute(
            """INSERT INTO candidate_recheck_schedule
               (candidate_id,interval_seconds,next_due_at,last_receipt_id,enabled,updated_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(candidate_id) DO UPDATE SET
                   interval_seconds=excluded.interval_seconds,
                   next_due_at=excluded.next_due_at,
                   last_receipt_id=excluded.last_receipt_id,
                   enabled=excluded.enabled,
                   updated_at=excluded.updated_at""",
            values,
        )
    return {
        "candidate_id": candidate_id,
        "scheduled": enabled,
        "enabled": enabled,
        "interval_seconds": interval,
        "next_due_at": next_due,
        "next_due_at_iso": _iso(next_due),
        "last_receipt_id": receipt_id,
        "reason": "scheduled" if enabled else "disabled",
        "idempotent": bool(
            previous is not None
            and bool(previous["enabled"]) == enabled
            and int(previous["interval_seconds"]) == interval
            and float(previous["next_due_at"]) == next_due
            and previous["last_receipt_id"] == receipt_id
        ),
    }


def recheck_candidate(repo: Path, candidate_id: str, *, project: str = "", completion=None,
                      operator: str = "local-recheck", interval_seconds: Optional[int] = None,
                      disable_schedule: bool = False, now=None) -> dict:
    """Freshly re-examine one candidate and isolate only its bound fact on failure.

    Temporary model errors produce a failed receipt plus ``pending_review``;
    they never become a pass and do not delete a previously published fact.
    ``interval_seconds`` opts into periodic rechecks after this explicit run;
    without it, no new schedule is created.  An existing schedule is retained.
    """
    if type(disable_schedule) is not bool:
        raise CandidateRecheckError("disable_schedule 必须是布尔值")
    if disable_schedule and interval_seconds is not None:
        raise CandidateRecheckError("interval_seconds 与 disable_schedule 不能同时使用")
    root = _root(repo)
    previous = _schedule_row(root, candidate_id)
    result = _recheck_once(root, candidate_id, project=project, completion=completion, operator=operator)
    schedule = None
    if disable_schedule:
        schedule = schedule_recheck(root, candidate_id, enabled=False, now=now)
    elif interval_seconds is not None or (previous and previous["enabled"]):
        schedule = schedule_recheck(
            root,
            candidate_id,
            interval_seconds=(interval_seconds if interval_seconds is not None
                              else int(previous["interval_seconds"])),
            enabled=True,
            now=now,
        )
    result["schedule"] = schedule
    return result


def _compact_exam(exam: dict) -> dict:
    return {key: exam.get(key) for key in (
        "candidate_id", "receipt_id", "outcome", "passed", "reason",
        "created_at", "promoted", "formal_written",
    )}


def _current_round_receipt(repo: Path, exam: dict) -> bool:
    if not exam.get("passed"):
        return False
    with _read_index(repo) as db:
        receipt = valid_receipt(db, exam["candidate_id"], repo=repo)
    return receipt is not None and int(receipt["id"]) == int(exam["receipt_id"])


def run_exam_batch(repo: Path, *, limit: int = DEFAULT_BATCH_LIMIT, project: str = "",
                   auto_promote: bool = False, operator: str = "local-exam-batch",
                   completion=None) -> dict:
    """Exam at most ``limit`` awaiting candidates; promotion is strictly opt-in.

    With ``auto_promote`` the just-created receipt must still be the latest
    currently valid pass.  ``promote_candidate`` then repeats all source,
    evidence and consistency checks in its own transaction; conflicts and other
    refusals are returned as per-item failures rather than being bypassed.
    """
    root = _root(repo)
    _limit(limit)
    if type(auto_promote) is not bool:
        raise CandidateRecheckError("auto_promote 必须是布尔值")
    candidates = list_candidates(
        root, project=project, status=AWAITING_EXAM, limit=limit, include_promoted=False,
    )
    results = []
    for candidate in candidates:
        try:
            exam = run_exam(root, candidate["id"], project=project, completion=completion)
            entry = _compact_exam(exam)
            if "evolution" in exam:
                entry["evolution"] = exam["evolution"]
            promotion = None
            if auto_promote and exam["passed"] and "evolution" not in exam:
                if _current_round_receipt(root, exam):
                    promotion = promote_candidate(
                        root, candidate["id"], project=project, operator=operator,
                    )
                else:
                    promotion = {"promoted": False, "reason": "current_round_pass_not_valid"}
                entry["promotion"] = promotion
                entry["ok"] = bool(promotion.get("promoted"))
                entry["promoted"] = bool(promotion.get("promoted"))
                entry["formal_written"] = bool(promotion.get("formal_written"))
                if not promotion.get("promoted"):
                    entry["reason"] = promotion.get("reason") or "promotion_rejected"
            else:
                entry["promotion"] = None
                entry["ok"] = bool(exam["passed"])
            results.append(entry)
        except (ValueError, OSError, sqlite3.Error, RuntimeError) as exc:
            results.append({
                "candidate_id": candidate["id"], "outcome": "error", "ok": False,
                "passed": False, "promoted": False, "formal_written": False,
                "reason": redact_text(" ".join(str(exc).split()))[:500],
                "error": type(exc).__name__, "promotion": None,
            })
    passed = sum(bool(item.get("passed")) for item in results)
    promoted = sum(bool(item.get("promoted")) for item in results)
    ok = all(item.get("ok") for item in results)
    return {
        "ok": ok,
        "action": "batch",
        "limit": limit,
        "selected": len(candidates),
        "processed": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "auto_promote": auto_promote,
        "promotion_attempted": sum(item.get("promotion") is not None for item in results),
        "promoted": promoted,
        "formal_written": sum(bool(item.get("formal_written")) for item in results),
        "results": results,
        "reason": "completed" if ok else "one_or_more_candidates_not_admitted",
    }


def _claim_due(repo: Path, *, limit: int, project: str, timestamp: float) -> list:
    with _index(repo) as db:
        db.execute(_SCHEDULE_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        if not _table_exists(db, "candidate_exam_receipt"):
            return []
        clauses = ["q.enabled=1", "q.next_due_at<=?", "c.origin='distill'",
                   "c.status IN (" + ",".join("?" for _ in EXAMINABLE_STATUSES) + ")",
                   "EXISTS (SELECT 1 FROM candidate_exam_receipt AS r "
                   "WHERE r.candidate_id=q.candidate_id)"]
        parameters = [timestamp, *sorted(EXAMINABLE_STATUSES)]
        if project:
            clauses.append("c.project=?")
            parameters.append(project)
        rows = db.execute(
            """SELECT q.*,c.project FROM candidate_recheck_schedule AS q
               JOIN prepared_candidate AS c ON c.id=q.candidate_id
               WHERE """ + " AND ".join(clauses) +
            " ORDER BY q.next_due_at,q.candidate_id LIMIT ?",
            (*parameters, limit),
        ).fetchall()
        claimed = []
        for row in rows:
            changed = db.execute(
                """UPDATE candidate_recheck_schedule
                   SET next_due_at=?,updated_at=?
                   WHERE candidate_id=? AND enabled=1 AND next_due_at=?""",
                (timestamp + int(row["interval_seconds"]), _iso(timestamp),
                 row["candidate_id"], row["next_due_at"]),
            ).rowcount
            if changed == 1:
                claimed.append({
                    **_row(row),
                    "claimed_next_due_at": timestamp + int(row["interval_seconds"]),
                })
        return claimed


def _finish_due(repo: Path, claim: dict, receipt_id) -> None:
    if receipt_id is None:
        return
    with _index(repo) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """UPDATE candidate_recheck_schedule SET last_receipt_id=?
               WHERE candidate_id=? AND next_due_at=?""",
            (int(receipt_id), claim["candidate_id"], claim["claimed_next_due_at"]),
        )


def run_due_rechecks(repo: Path, *, enabled: bool = False, limit: int = DEFAULT_BATCH_LIMIT,
                     project: str = "", completion=None, now=None,
                     operator: str = "scheduled-recheck") -> dict:
    """Run a bounded, reentrant batch of explicitly enrolled due rechecks.

    The default ``enabled=False`` performs no repository access or model call.
    Due rows are atomically moved to their next interval before model work, so
    another worker cannot claim the same interval.  Unenrolled and never-examined
    historical candidates are never selected, and due rechecks never promote.
    """
    _limit(limit)
    if type(enabled) is not bool:
        raise CandidateRecheckError("enabled 必须是布尔值")
    if not enabled:
        return {
            "ok": True, "action": "recheck_due", "enabled": False, "limit": limit,
            "selected": 0, "processed": 0, "passed": 0, "failed": 0,
            "pending_review": 0, "quarantined": 0, "results": [], "reason": "disabled",
        }
    root = _root(repo)
    timestamp = _timestamp(now)
    claimed = _claim_due(root, limit=limit, project=project, timestamp=timestamp)
    results = []
    for claim in claimed:
        try:
            result = _recheck_once(
                root, claim["candidate_id"], project=project, completion=completion, operator=operator,
            )
            _finish_due(root, claim, result.get("receipt_id"))
            results.append(result)
        except (ValueError, OSError, sqlite3.Error, RuntimeError) as exc:
            results.append({
                "candidate_id": claim["candidate_id"], "outcome": "error",
                "recheck_outcome": "pending_review", "ok": False, "passed": False,
                "review_pending": True, "review_reason": type(exc).__name__,
                "temporary_model_failure": False, "isolation_required": False,
                "isolated": False, "fact_deleted": False, "formal_written": False,
                "reason": redact_text(" ".join(str(exc).split()))[:500],
                "error": type(exc).__name__,
            })
    passed = sum(bool(item.get("passed")) for item in results)
    pending = sum(bool(item.get("review_pending")) for item in results)
    quarantined = sum(bool(item.get("isolated")) for item in results)
    ok = all(item.get("ok") for item in results)
    return {
        "ok": ok,
        "action": "recheck_due",
        "enabled": True,
        "limit": limit,
        "selected": len(claimed),
        "processed": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "pending_review": pending,
        "quarantined": quarantined,
        "results": results,
        "reason": "completed" if claimed and ok else "no_due_rechecks" if not claimed
                  else "one_or_more_rechecks_pending",
    }


def show_candidate(repo: Path, candidate_id: str) -> dict:
    """Read one candidate, its current eligibility, receipts and local audit."""
    root = _root(repo)
    _identifier(candidate_id)
    with _read_index(root) as db:
        candidate = _candidate(db, candidate_id)
        if candidate is None:
            raise CandidateRecheckError("候选不存在")
        source = _source_row(db, candidate.get("source_path"))
        inspection = _inspect_candidate(root, candidate, source)
        current_pass = valid_receipt(db, candidate, repo=root)
        receipts = []
        if _table_exists(db, "candidate_exam_receipt"):
            rows = db.execute(
                "SELECT " + _RECEIPT_COLUMNS + " FROM candidate_exam_receipt "
                "WHERE candidate_id=? ORDER BY id DESC", (candidate_id,),
            ).fetchall()
            for row in rows:
                item = _row(row)
                audit = _audit_json(item.pop("audit_json", None))
                item["audit"] = audit
                item["audit_valid_json"] = audit is not None
                receipts.append(item)
        publication = None
        publication_audits = []
        if _table_exists(db, "candidate_publication"):
            row = db.execute(
                "SELECT * FROM candidate_publication WHERE candidate_id=?", (candidate_id,)
            ).fetchone()
            publication = _row(row) if row is not None else None
        if _table_exists(db, "candidate_publication_audit"):
            for row in db.execute(
                "SELECT * FROM candidate_publication_audit WHERE candidate_id=? ORDER BY id DESC",
                (candidate_id,),
            ):
                item = _row(row)
                item["audit"] = _audit_json(item.pop("audit_json", None))
                publication_audits.append(item)
        schedule = None
        if _table_exists(db, "candidate_recheck_schedule"):
            row = db.execute(
                "SELECT * FROM candidate_recheck_schedule WHERE candidate_id=?", (candidate_id,)
            ).fetchone()
            schedule = _row(row) if row is not None else None
    public_candidate = {key: candidate.get(key) for key in (
        "id", "origin", "identity_key", "source_path", "fingerprint", "project",
        "summary", "keywords", "evidence", "status", "created_at",
    )}
    return {
        "ok": True,
        "candidate": public_candidate,
        "exam_eligible": inspection["ok"],
        "review_reason": inspection["reason"] or None,
        "valid_pass": current_pass is not None,
        "valid_receipt_id": current_pass.get("id") if current_pass else None,
        "latest_outcome": receipts[0]["outcome"] if receipts else None,
        "latest_reason": receipts[0]["reason"] if receipts else None,
        "receipts": receipts,
        "publication": publication,
        "publication_audits": publication_audits,
        "schedule": schedule,
    }
