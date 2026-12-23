"""Scheduled daily extraction with TB-idle-aware historical backfill."""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from pathlib import Path

from amem import backlog
from amem.knowledge import distill, find_knowledge, ingested_pending, isolate_evaluation_sources, maintenance_pending, status
from amem.llm import ModelError, complete_json, model_configured
from amem.redact import redact_text
from amem.store import atomic_write_text, log_daily_progress, resolve_memory_repo, search_memory
from amem.tb_distill import tb_completion_pool

TB_CONCURRENCY = 3


def _review(repo: Path, fresh: list[dict]) -> list[dict]:
    if not fresh:
        return []
    items = []
    seen = set()

    def add(source: str, text: str, new: bool) -> None:
        normalized = (source, text)
        if text and normalized not in seen:
            seen.add(normalized)
            items.append({"id": len(items) + 1, "source": source, "text": text[:450], "new": new})

    for item in fresh[:10]:
        add(item["source"], item["summary"], True)
    fresh_ids = {item["id"] for item in items}
    fresh_sources = {item["source"] for item in fresh}
    for item in fresh[:10]:
        terms = item["keywords"].split()[:3]
        for term in terms:
            for hit in find_knowledge(repo, term, item["project"], 4):
                if hit["path"] not in fresh_sources:
                    add(hit["path"], hit["summary"], False)
            old = search_memory(query=term, workspace=item["project"], scope="memory", limit=2, memory_repo=repo)
            for hit in old["entries"]:
                add(hit["source"], hit["entry"], False)
        if len(items) >= 28:
            break
    evidence = {item["id"]: item for item in items[:28]}
    if not any(not item["new"] for item in evidence.values()):
        return []
    payload = complete_json(
        '比较新增与已有知识。只记录证据充分的重复、可能过时或冲突，不因不同日期、分支、环境或口径就判矛盾。'
        '返回 {"review":[{"kind":"重复|可能过时|冲突","note":"简述建议核对什么","ids":[1,3]}]}。'
        '至少引用一个新增和一个已有条目，证据不足返回空数组。不要建议凭推断修改既有功能页。',
        {"items": list(evidence.values())},
    ).get("review")
    if not isinstance(payload, list) or len(payload) > 15:
        raise ModelError("知识复核响应不符合约定")
    findings = []
    for finding in payload:
        if not isinstance(finding, dict):
            continue
        kind, note, ids = finding.get("kind"), finding.get("note"), finding.get("ids")
        if (kind not in {"重复", "可能过时", "冲突"} or not isinstance(note, str)
                or not isinstance(ids, list) or any(type(i) is not int or i not in evidence for i in ids)
                or not (fresh_ids & set(ids)) or not (set(ids) - fresh_ids)):
            continue
        findings.append({"kind": kind, "note": redact_text(" ".join(note.split()))[:400],
                         "sources": list(dict.fromkeys(evidence[i]["source"] for i in ids)),
                         "evidence": [evidence[i] for i in dict.fromkeys(ids)]})
    return findings


def run(repo: Path, *, daily_since: date, today: date, use_tb: bool = False) -> dict:
    # Apply the guard before counting work or checking model credentials: an
    # excluded source is complete from the queue's perspective, not a failure.
    skipped = isolate_evaluation_sources(repo)
    since = daily_since.isoformat()
    daily_pending, historical_pending = maintenance_pending(repo, since)
    daily_limit = backlog.load_config().daily_max_per_run
    daily_over_limit = daily_pending > daily_limit
    daily_processed = historical_processed = historical_claimed = 0
    fresh = []
    prepared_candidates = 0
    errors = []
    completion = None
    decision = backlog.CapacityDecision(
        "unknown", 0, 0, 0, "当天资料优先；按当天每轮上限处理后读取 TB 容量",
    )
    historical_report = {
        "concurrency": 0, "leased": 0,
        **backlog.retry_status(repo, before=since, now=backlog.time.time()),
    }
    try:
        with ExitStack() as stack:
            if (daily_pending or historical_pending) and not model_configured():
                raise ModelError("已保存的模型配置或凭据不可用，待提炼队列保持原状")
            if daily_pending and daily_limit:
                if use_tb:
                    completion = stack.enter_context(tb_completion_pool(TB_CONCURRENCY))
                daily = distill(repo, limit=daily_limit, since=since, include_details=True,
                                completion=completion, concurrency=TB_CONCURRENCY if completion else 1,
                                backend="tb" if use_tb else "model")
                daily_processed = daily.get("processed", daily["extracted"])
                prepared_candidates += daily.get("prepared_candidates", 0)
                fresh.extend(daily["facts"])
                errors.extend(daily.get("errors", []))
            daily_pending, historical_pending = maintenance_pending(repo, since)
            # Daily work is attempted first. Overflow deferred by the cap must not
            # starve history; failures within an uncapped queue still block it.
            if (not daily_pending or daily_over_limit) and historical_pending:
                try:
                    decision = backlog.history_budget(repo, today)
                except Exception as exc:
                    # Capacity is advisory: unexpected reader failures must fail closed too.
                    detail = redact_text(" ".join(str(exc).split()))[:800]
                    reason = f"TB 容量读取失败（{type(exc).__name__}）"
                    if detail:
                        reason = f"{reason}：{detail}"
                    decision = backlog.CapacityDecision("unknown", 0, 0, 0, reason)
                    errors.append({"source": "capacity", "error": reason})
                if decision.budget:
                    if use_tb and completion is None:
                        completion = stack.enter_context(tb_completion_pool(decision.concurrency))
                    historical_report = backlog.distill_history(
                        repo, before=since, day=today, decision=decision,
                        completion=completion, concurrency=decision.concurrency,
                    )
                    historical_processed = historical_report.get("processed", historical_report["extracted"])
                    prepared_candidates += len(historical_report.get("candidates", []))
                    historical_claimed = historical_report["claimed"]
                    fresh.extend(historical_report["facts"])
                    errors.extend(historical_report.get("errors", []))
    except (ModelError, OSError) as exc:
        errors.append({"source": "tb" if use_tb else "model", "error": str(exc)})
    daily_pending, historical_pending = maintenance_pending(repo, since)
    findings = []
    try:
        findings = _review(repo, fresh)
    except ModelError as exc:
        errors.append({"source": "cross-reference", "error": str(exc)})
    timestamp = datetime.now().astimezone()
    note = repo / "knowledge" / "maintenance" / f"{today.isoformat()}.md"
    summary = {
        "completed_at": timestamp.isoformat(timespec="seconds"),
        "daily_since": since, "distill_backend": "tb" if use_tb else "model",
        "daily_processed": daily_processed, "daily_pending": daily_pending,
        "historical_processed": historical_processed, "historical_pending": historical_pending,
        "historical_claimed": historical_claimed,
        "historical_budget": decision.budget,
        "historical_concurrency": historical_report.get("concurrency", 0),
        "historical_daily_used": historical_report.get("daily_used", decision.daily_used),
        "historical_daily_remaining": (
            None if decision.daily_remaining is None
            else max(0, decision.daily_remaining - historical_claimed)
        ),
        "historical_retry_exhausted": historical_report.get("retry_exhausted", 0),
        "historical_retry_backoff": historical_report.get("retry_backoff", 0),
        "historical_failure_queue_1": historical_report.get("failure_queue_1", 0),
        "historical_failure_queue_2": historical_report.get("failure_queue_2", 0),
        "capacity_status": decision.status,
        "capacity_reason": decision.reason,
        "capacity_idle_slots": decision.idle_slots,
        "sources_processed": daily_processed + historical_processed,
        "sources_skipped": len(skipped), "skipped": skipped,
        "facts_extracted": len(fresh), "prepared_candidates": prepared_candidates, "review_items": len(findings),
        "pending": daily_pending + historical_pending, "ready": status(repo)["ready"],
        "errors": errors, "report": str(note),
    }
    if not (summary["sources_processed"] or summary["sources_skipped"] or daily_pending or errors):
        return summary
    lines = [
        f"## {timestamp.strftime('%H:%M:%S')} 整理结果", "",
        f"每日资料处理 {daily_processed} 份，待提炼 {daily_pending} 份。"
        f"历史资料处理 {historical_processed} 份，待提炼 {historical_pending} 份。"
        f"共提炼 {len(fresh)} 条，评测隔离跳过 {len(skipped)} 份（保留 skipped 记录）。",
        f"TB 容量：{decision.status}，历史预算 {decision.budget} 份，实际领取 {historical_claimed} 份。"
        f"原因：{decision.reason}", "",
        "### 新增或更新知识", "",
        *(f"- {item['summary']}（来源 `{item['source']}`）" for item in fresh),
        "", "### 评测隔离跳过", "",
        *(f"- `{item['source']}` · {item['reason']} · 规则 `{item['rule']}`" for item in skipped),
        "", "### 待复核", "",
        *(f"- **{item['kind']}** {item['note']} · " + "、".join(f"`{path}`" for path in item["sources"]) for item in findings),
        "", "### 执行问题", "",
        *(f"- `{item['source']}` · {item['error']}" for item in errors),
    ]
    previous = note.read_text(encoding="utf-8").rstrip() if note.exists() else f"# {today.isoformat()} 知识整理"
    atomic_write_text(note, previous + "\n\n" + "\n".join(lines).rstrip() + "\n")
    return summary


def _ingest_errors(result: dict) -> list[dict]:
    errors = []
    for item in result.get("errors", []):
        if not isinstance(item, dict):
            continue
        error = {"source": redact_text(str(item.get("source", "")))[:200],
                 "error": redact_text(str(item.get("error", "distill_failed")))[:500]}
        for field in ("attempt", "discarded"):
            if field in item:
                error[field] = item[field]
        errors.append(error)
    return errors


def run_ingest_only(repo: Path, *, limit: int | None, completion=None, use_tb=False) -> dict:
    pending = ingested_pending(repo)
    summary = {"scope": "ingest", "daily_pending": pending, "sources_processed": 0,
               "prepared_candidates": 0, "distill_backend": "tb" if use_tb else "model",
               "errors": []}
    if not pending:
        return summary
    try:
        with ExitStack() as stack:
            if use_tb and completion is None:
                if not model_configured():
                    from amem.pipeline_log import record_event
                    record_event(repo, "distill", backend="tb", outcome="not_configured", count=pending)
                    return {**summary, "mode": "fallback", "errors": [{"error": "model_not_configured"}]}
                completion = stack.enter_context(tb_completion_pool(TB_CONCURRENCY))
            result = distill(repo, limit=limit, oldest=True, completion=completion,
                             ingested_only=True, backend=summary["distill_backend"],
                             concurrency=TB_CONCURRENCY if use_tb else 1)
    except (ModelError, OSError) as exc:
        return {**summary, "errors": [{"error": type(exc).__name__}]}
    return {**summary, "daily_pending": ingested_pending(repo),
            "sources_processed": result.get("processed", 0),
            "prepared_candidates": result.get("prepared_candidates", 0),
            "mode": result.get("mode", ""),
            "errors": _ingest_errors(result)}


def _resume_failed(repo: Path) -> None:
    """Retry the last failure lane after cooldown, retaining partial checkpoints."""
    from amem.knowledge import _index

    if not (repo / ".amem" / "knowledge.sqlite3").is_file():
        return
    with _index(repo) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""INSERT OR IGNORE INTO retry_cooldown(path, fingerprint, retry_after)
                      SELECT path, fingerprint, 0 FROM source WHERE state='failed'""")
        db.execute("""UPDATE source SET state='pending', attempts=2
                      WHERE state='failed' AND EXISTS (
                        SELECT 1 FROM retry_cooldown r WHERE r.path=source.path
                        AND r.fingerprint=source.fingerprint AND r.retry_after<=?)""",
                   (backlog.time.time(),))
        db.execute("""INSERT OR IGNORE INTO failure_queue_2(path,fingerprint,queued_at)
                      SELECT path,fingerprint,CURRENT_TIMESTAMP FROM source
                      WHERE state='pending' AND attempts=2""")
        db.execute("""DELETE FROM retry_cooldown WHERE NOT EXISTS (
                      SELECT 1 FROM source s WHERE s.path=retry_cooldown.path
                      AND s.fingerprint=retry_cooldown.fingerprint AND s.state='failed')""")


def run_scheduled(repo: Path, *, use_tb: bool = False) -> dict:
    """Drain eligible batches, rechecking new inputs and TB capacity between claims."""
    # A failed source cannot monopolize an otherwise unlimited pass.
    retry_cutoff = backlog.time.time()
    _resume_failed(repo)
    summary = run_ingest_only(repo, limit=None, use_tb=use_tb)
    if summary["daily_pending"] and not summary["errors"]:
        # Partial input checkpoints stay ahead of history.
        return summary
    if summary.get("mode") == "fallback":
        return summary
    before = date.today() + timedelta(days=1)
    if not maintenance_pending(repo, before.isoformat())[1]:
        return summary
    isolate_evaluation_sources(repo)
    summary.update(scope="ingest+history", historical_claimed=0, historical_processed=0)
    with ExitStack() as stack:
        completion = None
        while True:
            today = date.today()
            before = (today + timedelta(days=1)).isoformat()
            decision = backlog.history_budget(repo, today)
            summary.update(capacity_status=decision.status, capacity_reason=decision.reason,
                           historical_budget=decision.budget, historical_daily_used=decision.daily_used)
            if not decision.budget:
                break
            if not model_configured():
                summary["errors"].append({"error": "model_not_configured"})
                break
            if use_tb and completion is None:
                completion = stack.enter_context(tb_completion_pool(decision.concurrency))
            result = backlog.distill_history(repo, before=before, day=today, decision=decision,
                                             completion=completion, concurrency=decision.concurrency,
                                             retry_cutoff=retry_cutoff)
            summary["historical_daily_used"] = result["daily_used"]
            summary["historical_claimed"] += result["claimed"]
            summary["historical_processed"] += result["processed"]
            summary["sources_processed"] += result["processed"]
            summary["prepared_candidates"] += len(result["candidates"])
            summary["errors"].extend(_ingest_errors(result))
            if result.get("es_sync_warning"):
                summary["es_sync_warning"] = result["es_sync_warning"]
            if not result["claimed"]:
                break
            if ingested_pending(repo) > summary["daily_pending"]:
                # Release the historical worker pool before handling fresh inputs.
                stack.close()
                completion = None
                fresh = run_ingest_only(repo, limit=None, use_tb=use_tb)
                summary["daily_pending"] = fresh["daily_pending"]
                summary["sources_processed"] += fresh["sources_processed"]
                summary["prepared_candidates"] += fresh["prepared_candidates"]
                summary["errors"].extend(fresh["errors"])
            if not result["processed"] and not result["errors"]:
                break
    summary["daily_pending"] = ingested_pending(repo)
    summary["historical_pending"] = max(0, maintenance_pending(repo, before)[1] - summary["daily_pending"])
    counts = backlog.retry_status(repo, before=before)
    for key in ("retry_exhausted", "retry_backoff", "failure_queue_1", "failure_queue_2"):
        summary["historical_" + key] = counts[key]
    return summary


def run_scheduled_rechecks(repo: Path, *, enabled: bool = False, limit: int = 3,
                           completion=None, now=None) -> dict:
    """Optional candidate maintenance; disabled calls do not access the Vault."""
    from amem.candidate_recheck import run_due_rechecks

    return run_due_rechecks(
        repo, enabled=enabled, limit=limit, completion=completion, now=now,
    )


def _scheduled_rechecks_enabled() -> bool:
    return os.environ.get("AMEM_LEGACY_EXAM") == "1" and os.environ.get(
        "AMEM_CANDIDATE_RECHECK", "0",
    ).strip().casefold() in {
        "1", "true", "yes", "on",
    }


def _scheduled_recheck_limit() -> int:
    from amem.candidate_recheck import DEFAULT_BATCH_LIMIT, MAX_BATCH_LIMIT

    try:
        value = int(os.environ.get("AMEM_CANDIDATE_RECHECK_LIMIT", str(DEFAULT_BATCH_LIMIT)))
    except ValueError:
        return DEFAULT_BATCH_LIMIT
    return value if 1 <= value <= MAX_BATCH_LIMIT else DEFAULT_BATCH_LIMIT


def main() -> None:
    cache = Path.home() / "Library" / "Application Support" / "amem"
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / "knowledge-maintenance.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        repo = resolve_memory_repo()
        summary = run_scheduled(
            repo, use_tb=os.environ.get("AMEM_DISTILL_BACKEND") == "tb",
        )
        if _scheduled_rechecks_enabled():
            rechecks = run_scheduled_rechecks(
                repo, enabled=True, limit=_scheduled_recheck_limit(),
            )
            summary["candidate_rechecks"] = rechecks
            if not rechecks["ok"]:
                summary["errors"].append({
                    "source": "candidate_recheck", "error": rechecks["reason"],
                })
        summary["completed_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        atomic_write_text(cache / "knowledge-maintenance.json",
                          json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        if summary["errors"]:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
