"""TB-idle-aware, durable scheduling for the historical knowledge backlog."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from amem.candidate_stage import stage_extracted
from amem.knowledge import _clear_failure_queues, _index, _record_source_failure, _source_results
from amem.llm import ModelError
from amem.redact import redact_text

_STATE_SQL = """
CREATE TABLE IF NOT EXISTS backlog_day (
    day TEXT PRIMARY KEY, claimed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS backlog_retry (
    path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
    retry_after REAL NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS backlog_claim (
    path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, claimed_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class BacklogConfig:
    """Conservative resource limits; all values can be set through the environment."""

    max_per_run: int = 4
    max_per_day: int | None = None
    max_concurrency: int = 2
    backoff_seconds: float = 900.0
    max_attempts: int = 3
    capacity_max_age_seconds: float = 120.0
    daily_max_per_run: int = 10


@dataclass(frozen=True)
class CapacitySignal:
    status: str
    idle_slots: int
    reason: str


@dataclass(frozen=True)
class CapacityDecision:
    status: str
    idle_slots: int
    budget: int
    concurrency: int
    reason: str
    daily_used: int = 0
    daily_remaining: int | None = None


def _env_number(names: tuple[str, ...], default: float, low: float, high: float,
               *, integer: bool = False) -> int | float:
    for name in names:
        raw = os.environ.get(name)
        if raw is None:
            continue
        try:
            value = int(raw) if integer else float(raw)
        except ValueError:
            break
        if value == value and value not in {float("inf"), float("-inf")}:
            return max(low, min(value, high))
        break
    return int(default) if integer else default


def load_config() -> BacklogConfig:
    # Daily accounting is retained, but an unconfigured day is unlimited.
    # Keep explicit numeric overrides for operators who deliberately need a cap.
    daily_limit = _env_number(
        ("AMEM_BACKLOG_MAX_PER_DAY", "AMEM_BACKLOG_DAILY_LIMIT"), -1, -1, 256, integer=True,
    )
    return BacklogConfig(
        max_per_run=_env_number(
            ("AMEM_BACKLOG_MAX_PER_RUN", "AMEM_BACKLOG_ROUND_LIMIT"), 4, 0, 64, integer=True,
        ),
        max_per_day=None if daily_limit < 0 else daily_limit,
        max_concurrency=_env_number(
            ("AMEM_BACKLOG_MAX_CONCURRENCY", "AMEM_BACKLOG_CONCURRENCY"), 2, 1, 16, integer=True,
        ),
        backoff_seconds=_env_number(
            ("AMEM_BACKLOG_BACKOFF_SECONDS", "AMEM_BACKLOG_RETRY_BACKOFF_SECONDS"), 900, 0, 86_400,
        ),
        max_attempts=_env_number(("AMEM_BACKLOG_MAX_ATTEMPTS",), 3, 1, 10, integer=True),
        capacity_max_age_seconds=_env_number(
            ("AMEM_TB_CAPACITY_MAX_AGE_SECONDS",), 120, 10, 3600,
        ),
        daily_max_per_run=_env_number(
            ("AMEM_DAILY_MAX_PER_RUN",), 10, 0, 64, integer=True,
        ),
    )


def _capacity_path() -> Path:
    configured = os.environ.get("AMEM_TB_CAPACITY_FILE") or os.environ.get("AMEM_TB_WORKER_STATE")
    if configured:
        return Path(configured).expanduser()
    data_dir = Path(os.environ.get("TB_DATA_DIR", "~/.tb")).expanduser()
    return data_dir / "workers" / "worker.state.json"


def _unknown(reason: str) -> CapacitySignal:
    return CapacitySignal("unknown", 0, reason)


def _heartbeat_fresh(payload: dict, now: float, max_age: float) -> bool:
    stamp = payload.get("heartbeat_at")
    if stamp is None:
        return True
    if not isinstance(stamp, str):
        return False
    try:
        heartbeat = datetime.fromisoformat(stamp)
        if heartbeat.tzinfo is None:
            heartbeat = heartbeat.astimezone()
        age = now - heartbeat.timestamp()
    except (ValueError, OSError):
        return False
    return -30 <= age <= max_age


def parse_capacity(payload: object, *, pending_tasks: int = 0, now: float | None = None,
                   max_age: float = 120) -> CapacitySignal:
    """Parse a normalized signal or TB's workers/worker.state.json payload.

    No field is inferred from human-readable CLI output. Explicit ``idle_slots``
    is accepted for a machine-generated capacity snapshot; normal TB worker
    state is derived from concurrency, active tasks and pending business tasks.
    """

    if not isinstance(payload, dict) or type(pending_tasks) is not int or pending_tasks < 0:
        return _unknown("TB 容量信号不是有效的对象")
    now = time.time() if now is None else now
    if not _heartbeat_fresh(payload, now, max_age):
        return _unknown("TB 容量信号缺失、过期或时间无效")

    explicit = payload.get("idle_slots", payload.get("available_slots"))
    if explicit is not None:
        if type(explicit) is not int or explicit < 0 or explicit > 1024:
            return _unknown("TB 空闲槽位字段无效")
        status = payload.get("status", "idle" if explicit else "busy")
        if not isinstance(status, str) or status not in {"idle", "busy", "unknown"}:
            return _unknown("TB 容量状态字段无效")
        if status == "unknown":
            return _unknown("TB 容量来源明确报告 unknown")
        if status == "busy" or pending_tasks:
            return CapacitySignal("busy", 0, "TB 有业务任务运行或排队")
        reason = payload.get("reason")
        reason = " ".join(reason.split())[:240] if isinstance(reason, str) and reason.strip() else ""
        return CapacitySignal("idle", explicit, reason or f"TB 报告 {explicit} 个空闲槽位")

    if type(payload.get("running")) is not bool:
        return _unknown("TB Worker 缺少可解析的 running 状态")
    concurrency = payload.get("concurrency")
    if type(concurrency) is not int or not 1 <= concurrency <= 1024:
        return _unknown("TB Worker 缺少有效的 concurrency")
    active = payload.get("current_tasks")
    if active is None:
        current_task = payload.get("current_task")
        if current_task is not None and not isinstance(current_task, str):
            return _unknown("TB Worker 的 current_task 字段无效")
        active = [{}] if current_task else []
    if not isinstance(active, list) or any(not isinstance(item, dict) for item in active):
        return _unknown("TB Worker 的 current_tasks 字段无效")
    if not payload["running"] and active:
        return _unknown("TB Worker 已停止但仍报告活动任务")
    if len(active) > concurrency:
        return _unknown("TB Worker 活动任务数超过并发上限")
    if pending_tasks:
        return CapacitySignal("busy", 0, f"TB 有 {pending_tasks} 份业务任务排队")
    idle = concurrency - len(active)
    if idle <= 0:
        return CapacitySignal("busy", 0, f"TB {len(active)}/{concurrency} 个业务槽位均在运行")
    if not payload["running"]:
        return CapacitySignal("idle", idle, f"TB Worker 已停止，{idle} 个槽位可供本轮历史使用")
    return CapacitySignal(
        "idle", idle, f"TB 业务占用 {len(active)}/{concurrency}，剩余 {idle} 个槽位",
    )


def read_capacity(path: Path | None = None, *, now: float | None = None) -> CapacitySignal:
    """Read TB state without running TB, creating queues, or starting workers."""

    path = _capacity_path() if path is None else Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _unknown("TB Worker 容量信号缺失")
    except json.JSONDecodeError:
        return _unknown("TB Worker 容量信号不是有效 JSON")
    except UnicodeDecodeError:
        return _unknown("TB Worker 容量信号不是有效 UTF-8")
    except OSError as exc:
        return _unknown(f"TB Worker 容量信号不可读（{type(exc).__name__}）")

    pending = 0
    if isinstance(payload, dict):
        raw_pending = payload.get("pending_tasks", payload.get("pending", 0))
        if isinstance(raw_pending, list):
            pending = len(raw_pending)
        elif type(raw_pending) is int and raw_pending >= 0:
            pending = raw_pending
        else:
            return _unknown("TB 排队任务字段无效")
    # Worker state and the business queue together prevent filling slots that a
    # queued business task is about to occupy. Missing directories mean no tasks.
    if not (isinstance(payload, dict) and ("pending_tasks" in payload or "pending" in payload)):
        pending_dir = path.parent.parent / "tasks" / "pending"
        try:
            pending = sum(1 for item in pending_dir.glob("*.json") if item.is_file())
        except OSError as exc:
            return _unknown(f"TB 排队任务不可读（{type(exc).__name__}）")
    return parse_capacity(
        payload, pending_tasks=pending, now=now,
        max_age=load_config().capacity_max_age_seconds,
    )


def _day_value(day: date | str) -> str:
    return day.isoformat() if isinstance(day, date) else str(day)


def _daily_used(db: sqlite3.Connection, day: str) -> int:
    row = db.execute("SELECT claimed FROM backlog_day WHERE day=?", (day,)).fetchone()
    return int(row[0]) if row else 0


def history_budget(repo: Path, day: date | str, *, config: BacklogConfig | None = None,
                   now: float | None = None) -> CapacityDecision:
    config = config or load_config()
    signal = read_capacity(now=now)
    with _index(repo) as db:
        db.executescript(_STATE_SQL)
        used = _daily_used(db, _day_value(day))
    remaining = None if config.max_per_day is None else max(0, config.max_per_day - used)
    if signal.status != "idle":
        budget = 0
        reason = signal.reason
    else:
        budget = min(signal.idle_slots, config.max_per_run)
        if remaining is not None:
            budget = min(budget, remaining)
        if config.max_per_run == 0:
            reason = "历史每轮上限配置为 0"
        elif remaining == 0:
            reason = f"历史每日上限已用完（{used}/{config.max_per_day}）"
        elif budget == 0:
            reason = "TB 没有空闲槽位"
        elif remaining is None:
            reason = f"{signal.reason}；不设每日累计上限（今日已领取 {used} 份）"
        else:
            reason = f"{signal.reason}；每日额度剩余 {remaining} 份"
    concurrency = min(budget, signal.idle_slots, config.max_concurrency)
    return CapacityDecision(
        signal.status, signal.idle_slots, budget, concurrency, reason,
        daily_used=used, daily_remaining=remaining,
    )


def retry_status(repo: Path, *, before: str, config: BacklogConfig | None = None,
                 now: float | None = None) -> dict[str, int]:
    """失败队列与已丢弃数量，即使没有 pending 历史也用于维护摘要。"""
    config = config or load_config()
    now = time.time() if now is None else now
    with _index(repo) as db:
        db.executescript(_STATE_SQL)
        return _retry_counts(db, before, config, now)


def _retry_counts(db: sqlite3.Connection, before: str, config: BacklogConfig, now: float) -> dict[str, int]:
    # sessions/inputs 只能由 staged ingest 专用路径处理，不计入历史重试。
    not_ingest = "AND NOT (s.path GLOB 'sessions/inputs/*.md' AND s.path NOT GLOB 'sessions/inputs/*/*')"
    exhausted = db.execute(
        f"""SELECT COUNT(*) FROM source AS s
            WHERE s.source_day<? AND (s.state='failed' OR (s.state='pending' AND s.attempts>=?)) {not_ingest}""",
        (before, config.max_attempts),
    ).fetchone()[0]
    backing_off = db.execute(
        f"""SELECT COUNT(*) FROM source AS s JOIN backlog_retry AS r
           ON r.path=s.path AND r.fingerprint=s.fingerprint
           WHERE s.state='pending' AND s.source_day<? AND s.attempts<? AND r.retry_after>? {not_ingest}""",
        (before, config.max_attempts, now),
    ).fetchone()[0]
    leased = db.execute(
        f"""SELECT COUNT(*) FROM source AS s JOIN backlog_claim AS c
           ON c.path=s.path AND c.fingerprint=s.fingerprint
           WHERE s.state='pending' AND s.source_day<? AND s.attempts<? AND c.claimed_at>? {not_ingest}""",
        (before, config.max_attempts, now - max(3600, config.backoff_seconds * 4)),
    ).fetchone()[0]
    queue_counts = []
    for table in ("failure_queue_1", "failure_queue_2"):
        queue_counts.append(db.execute(
            f"""SELECT COUNT(*) FROM {table} AS q JOIN source AS s ON s.path=q.path AND s.fingerprint=q.fingerprint
                WHERE s.state='pending' AND s.source_day<? {not_ingest}""",
            (before,),
        ).fetchone()[0])
    return {"retry_exhausted": exhausted, "retry_backoff": backing_off, "leased": leased,
            "failure_queue_1": queue_counts[0], "failure_queue_2": queue_counts[1]}


def _claim(repo: Path, before: str, day: str, decision: CapacityDecision,
           config: BacklogConfig, now: float, retry_cutoff: float | None = None
           ) -> tuple[list[sqlite3.Row], int, dict[str, int]]:
    lease_started_before = now - max(3600, config.backoff_seconds * 4)
    with _index(repo) as db:
        db.executescript(_STATE_SQL)
        db.execute("BEGIN IMMEDIATE")
        used = _daily_used(db, day)
        limit = decision.budget
        if config.max_per_day is not None:
            limit = min(limit, max(0, config.max_per_day - used))
        rows = []
        if limit:
            rows = db.execute(
                """SELECT s.* FROM source AS s
                   LEFT JOIN backlog_retry AS r ON r.path=s.path AND r.fingerprint=s.fingerprint
                   LEFT JOIN backlog_claim AS c ON c.path=s.path AND c.fingerprint=s.fingerprint
                   WHERE (s.state='pending' OR s.redistill_requested=1) AND s.source_day<? AND s.attempts<?
                     AND (s.redistill_requested=1 OR NOT EXISTS (SELECT 1 FROM fact f WHERE f.path=s.path))
                     AND NOT (s.path GLOB 'sessions/inputs/*.md' AND s.path NOT GLOB 'sessions/inputs/*/*')
                     AND (r.path IS NULL OR r.retry_after<=?)
                     AND (c.path IS NULL OR c.claimed_at<=?)
                   ORDER BY CASE WHEN EXISTS(SELECT 1 FROM failure_queue_1 q WHERE q.path=s.path AND q.fingerprint=s.fingerprint) THEN 0
                                  WHEN EXISTS(SELECT 1 FROM failure_queue_2 q WHERE q.path=s.path AND q.fingerprint=s.fingerprint) THEN 1
                                  ELSE 2 END,(s.state='pending') DESC,s.rowid ASC LIMIT ?""",
                (before, config.max_attempts, now if retry_cutoff is None else retry_cutoff, lease_started_before, limit),
            ).fetchall()
            for row in rows:
                db.execute(
                    """INSERT INTO backlog_claim(path,fingerprint,claimed_at) VALUES(?,?,?)
                       ON CONFLICT(path) DO UPDATE SET fingerprint=excluded.fingerprint,
                           claimed_at=excluded.claimed_at""",
                    (row["path"], row["fingerprint"], now),
                )
            db.execute(
                """INSERT INTO backlog_day(day,claimed) VALUES(?,?)
                   ON CONFLICT(day) DO UPDATE SET claimed=claimed+excluded.claimed""",
                (day, len(rows)),
            )
        counts = _retry_counts(db, before, config, now)
        return rows, used + len(rows), counts


def distill_history(repo: Path, *, before: str, day: date | str, decision: CapacityDecision,
                    config: BacklogConfig | None = None, completion=None,
                    concurrency: int | None = None, now: float | None = None,
                    retry_cutoff: float | None = None) -> dict:
    """Atomically claim one batch and run it through knowledge's existing extractor.

    Claims are counted for daily reporting, and for any explicit daily cap, even when extraction fails.
    Failed rows stay pending and receive a retry timestamp; exhausted rows are
    retained for inspection but no longer claimed. Other rows continue normally.
    """

    config = config or load_config()
    now = time.time() if now is None else now
    day = _day_value(day)
    details: list[dict] = []
    errors: list[dict] = []
    if decision.budget <= 0:
        with _index(repo) as db:
            db.executescript(_STATE_SQL)
            counts = _retry_counts(db, before, config, now)
        return {"mode": "llm", "extracted": 0, "awaiting_exam": 0, "skipped": 0,
                "processed": 0, "facts": details, "errors": errors,
                "claimed": 0, "daily_used": decision.daily_used, "concurrency": 0, **counts}

    rows, daily_used, _ = _claim(repo, before, day, decision, config, now, retry_cutoff)
    from amem.knowledge import _is_working_material, _publish_mode
    awaiting_exam = skipped = 0
    indexed_paths: set[str] = set()
    from amem.pipeline_log import distill_reasons, record_event
    workers = min(len(rows), decision.concurrency, concurrency or decision.concurrency)
    results = _source_results(repo, rows, completion, workers) if rows else ()
    for row, facts, error in results:
        claim = (row["path"], row["fingerprint"], now)
        parts = row["path"].split("/")
        agent = parts[1] if parts[0] == "history" and len(parts) > 2 else ("tb" if parts[0] == "tasks" else "")
        log_fields = {"agent": agent, "project": row["project"], "source": row["path"],
                      "source_day": row["source_day"], "backend": "tb" if completion else "model"}
        owns_claim = "SELECT 1 FROM backlog_claim WHERE path=? AND fingerprint=? AND claimed_at=?"
        release_claim = "DELETE FROM backlog_claim WHERE path=? AND fingerprint=? AND claimed_at=?"
        try:
            if error is not None:
                raise error
            if not facts and getattr(facts, "failures", []):
                raise ModelError("候选未通过原文校验，保留待处理")
            with _index(repo) as db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute(owns_claim, claim).fetchone():
                    continue
                existing = db.execute(
                    "SELECT fingerprint,state FROM source WHERE path=?", (row["path"],),
                ).fetchone()
                if (not existing or existing["fingerprint"] != row["fingerprint"]
                        or existing["state"] != "pending"
                        or db.execute("SELECT 1 FROM fact WHERE path=? LIMIT 1", (row["path"],)).fetchone()):
                    db.execute(release_claim, claim)
                    continue
                if _publish_mode() == "direct":
                    # 准入通过即写入正式事实表（AMEM_PUBLISH_MODE=direct）；
                    # 准入校验与 staged 模式完全一致，差别只在落点与状态词。
                    # 工作材料（tasks/、evals/）例外：只进预备库等复核，不进正式事实表。
                    working = _is_working_material(row["path"], repo)
                    published = []
                    if working:
                        staged = [fact for fact in facts if stage_extracted(db, row, fact)]
                    else:
                        for fact in facts:
                            if db.execute("SELECT 1 FROM fact WHERE path=? AND summary=?",
                                          (row["path"], fact["summary"])).fetchone():
                                continue
                            db.execute(
                                "INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
                                (row["path"], fact["summary"], fact["keywords"], fact["evidence"]),
                            )
                            published.append(fact)
                        staged = published
                    db.execute("UPDATE source SET state=? WHERE path=?",
                               (("awaiting_exam" if working else "extracted")
                                if staged else "skipped", row["path"]))
                else:
                    staged = [fact for fact in facts if stage_extracted(db, row, fact)]
                    db.execute("UPDATE source SET state=? WHERE path=?",
                               ("awaiting_exam" if staged else "skipped", row["path"]))
                _clear_failure_queues(db, row["path"])
                db.execute("DELETE FROM backlog_retry WHERE path=? AND fingerprint=?", claim[:2])
                db.execute(release_claim, claim)
            record_event(repo, "distill", **log_fields, outcome="staged" if staged else "no_fact",
                         count=len(staged), reasons=distill_reasons(rejected=getattr(facts, "failures", ())))
            if staged:
                record_event(repo, "prepare", **log_fields, outcome="staged", count=len(staged))
                awaiting_exam += 1
                indexed_paths.add(row["path"])
                details.extend({"source": row["path"], "project": row["project"], **fact}
                               for fact in staged)
            else:
                skipped += 1
        except (ModelError, OSError, UnicodeError) as exc:
            with _index(repo) as db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute(owns_claim, claim).fetchone():
                    continue
                current = db.execute(
                    "SELECT fingerprint,state,attempts FROM source WHERE path=?", (row["path"],),
                ).fetchone()
                if (current and current["fingerprint"] == row["fingerprint"]
                        and current["state"] == "pending"
                        and not db.execute("SELECT 1 FROM fact WHERE path=? LIMIT 1", (row["path"],)).fetchone()):
                    _record_source_failure(db, row, exc)
                    db.execute(
                        """INSERT INTO backlog_retry(path,fingerprint,retry_after,last_error)
                           VALUES(?,?,?,?) ON CONFLICT(path) DO UPDATE SET
                               fingerprint=excluded.fingerprint,retry_after=excluded.retry_after,
                               last_error=excluded.last_error""",
                        (row["path"], row["fingerprint"], now + config.backoff_seconds,
                         redact_text(str(exc))[:1000]),
                    )
                db.execute(release_claim, claim)
            record_event(repo, "distill", **log_fields, outcome="error",
                         reasons=distill_reasons(exc, getattr(facts, "failures", ())))
            errors.append({"source": row["path"], "error": str(exc)})

    with _index(repo) as db:
        counts = _retry_counts(db, before, config, now)
    es_status = {}
    if indexed_paths:
        from amem.index_service import sync_paths
        try:
            sync_paths(repo, sorted(indexed_paths))
        except (RuntimeError, OSError, ValueError, sqlite3.Error):
            es_status["es_sync_warning"] = "增量 ES 写入未完成；可使用 amem index sync 重试"
    return {"mode": "llm", "extracted": 0, "awaiting_exam": awaiting_exam, "skipped": skipped,
            "processed": awaiting_exam + skipped, "facts": [], "candidates": details, "errors": errors,
            "claimed": len(rows), "daily_used": daily_used,
            "concurrency": max(1, workers) if rows else 0, **counts, **es_status}
