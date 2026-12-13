"""Scheduled extraction of daily materials with a small historical backfill."""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import ExitStack
from datetime import date, datetime
from pathlib import Path

from amem.knowledge import claim_daily_history_attempt, distill, find_knowledge, maintenance_pending, status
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
    since = daily_since.isoformat()
    daily_pending, historical_pending = maintenance_pending(repo, since)
    daily_processed = historical_processed = 0
    fresh = []
    errors = []
    completion = None
    try:
        with ExitStack() as stack:
            if (daily_pending or historical_pending) and not model_configured():
                raise ModelError("已保存的模型配置或凭据不可用，待提炼队列保持原状")
            if daily_pending:
                if use_tb:
                    completion = stack.enter_context(tb_completion_pool(TB_CONCURRENCY))
                daily = distill(repo, limit=None, since=since, include_details=True,
                                completion=completion, concurrency=TB_CONCURRENCY if completion else 1)
                daily_processed = daily["extracted"]
                fresh.extend(daily["facts"])
                errors.extend(daily.get("errors", []))
            daily_pending, historical_pending = maintenance_pending(repo, since)
            if not daily_pending and historical_pending and claim_daily_history_attempt(repo, today.isoformat()):
                if use_tb and completion is None:
                    completion = stack.enter_context(tb_completion_pool(TB_CONCURRENCY))
                backlog = distill(repo, limit=1, before=since, oldest=True, include_details=True, completion=completion)
                historical_processed = backlog["extracted"]
                fresh.extend(backlog["facts"])
                errors.extend(backlog.get("errors", []))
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
        "sources_processed": daily_processed + historical_processed,
        "facts_extracted": len(fresh), "review_items": len(findings),
        "pending": daily_pending + historical_pending, "ready": status(repo)["ready"],
        "errors": errors, "report": str(note),
    }
    if not (summary["sources_processed"] or daily_pending or errors):
        return summary
    lines = [
        f"## {timestamp.strftime('%H:%M:%S')} 整理结果", "",
        f"每日资料处理 {daily_processed} 份，待提炼 {daily_pending} 份。"
        f"历史资料处理 {historical_processed} 份，待提炼 {historical_pending} 份。"
        f"共提炼 {len(fresh)} 条。", "",
        "### 新增或更新知识", "",
        *(f"- {item['summary']}（来源 `{item['source']}`）" for item in fresh),
        "", "### 待复核", "",
        *(f"- **{item['kind']}** {item['note']} · " + "、".join(f"`{path}`" for path in item["sources"]) for item in findings),
        "", "### 执行问题", "",
        *(f"- `{item['source']}` · {item['error']}" for item in errors),
    ]
    previous = note.read_text(encoding="utf-8").rstrip() if note.exists() else f"# {today.isoformat()} 知识整理"
    atomic_write_text(note, previous + "\n\n" + "\n".join(lines).rstrip() + "\n")
    return summary


def main() -> None:
    cache = Path.home() / "Library" / "Application Support" / "amem"
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / "knowledge-maintenance.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        repo = resolve_memory_repo()
        today = datetime.now().astimezone().date()
        daily_since = date.fromisoformat(os.environ["AMEM_DAILY_SINCE"])
        summary = run(repo, daily_since=daily_since, today=today,
                      use_tb=os.environ.get("AMEM_DISTILL_BACKEND") == "tb")
        blocked = summary["daily_pending"] or summary["errors"]
        if summary["sources_processed"] or blocked:
            report = Path(summary["report"]).relative_to(repo).with_suffix("").as_posix()
            log_daily_progress(
                "每日知识整理", project="agent-memory", agent="amem", key="knowledge-maintenance",
                summary=f"每日资料处理 {summary['daily_processed']} 份，待提炼 {summary['daily_pending']} 份。"
                        f"历史资料处理 {summary['historical_processed']} 份，待提炼 {summary['historical_pending']} 份。"
                        f"本轮提炼 {summary['facts_extracted']} 条。[[{report}]]",
                status="blocked" if blocked else "done", memory_repo=repo,
            )
        atomic_write_text(cache / "knowledge-maintenance.json",
                          json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        if blocked:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
