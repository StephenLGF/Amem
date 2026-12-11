"""Scheduled, bounded consolidation of newly archived and revised knowledge."""

from __future__ import annotations

import fcntl
import json
from datetime import datetime
from pathlib import Path

from amem.knowledge import distill, find_knowledge
from amem.llm import ModelError, complete_json, model_configured
from amem.redact import redact_text
from amem.store import atomic_write_text, log_daily_progress, resolve_memory_repo, search_memory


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


def run(repo: Path) -> dict:
    if not model_configured():
        raise ModelError("已保存的模型配置或凭据不可用，待提炼队列保持原状")
    recent = distill(repo, limit=3, include_details=True)
    backlog = distill(repo, limit=1, oldest=True, include_details=True)
    fresh = [*recent["facts"], *backlog["facts"]]
    errors = [*recent.get("errors", []), *backlog.get("errors", [])]
    findings = []
    try:
        findings = _review(repo, fresh)
    except ModelError as exc:
        errors.append({"source": "cross-reference", "error": str(exc)})
    timestamp = datetime.now().astimezone()
    note = repo / "knowledge" / "maintenance" / f"{timestamp.date().isoformat()}.md"
    summary = {
        "completed_at": timestamp.isoformat(timespec="seconds"),
        "sources_processed": recent["extracted"] + backlog["extracted"],
        "facts_extracted": len(fresh), "review_items": len(findings),
        "pending": backlog["pending"], "ready": backlog["ready"],
        "errors": errors, "report": str(note),
    }
    lines = [
        f"# {timestamp.date().isoformat()} 知识整理", "",
        f"处理 {summary['sources_processed']} 份，提炼 {len(fresh)} 条，待提炼 {summary['pending']} 份。", "",
        "## 新增或更新知识", "",
        *(f"- {item['summary']}（来源 `{item['source']}`）" for item in fresh),
        "", "## 待复核", "",
        *(f"- **{item['kind']}** {item['note']} · " + "、".join(f"`{path}`" for path in item["sources"]) for item in findings),
        "", "## 执行问题", "",
        *(f"- `{item['source']}` · {item['error']}" for item in errors),
    ]
    atomic_write_text(note, "\n".join(lines).rstrip() + "\n")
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
        summary = run(repo)
        if summary["sources_processed"] or summary["errors"]:
            report = Path(summary["report"]).relative_to(repo).with_suffix("").as_posix()
            log_daily_progress(
                "每日知识整理", project="agent-memory", agent="amem", key="knowledge-maintenance",
                summary=f"处理 {summary['sources_processed']} 份，提炼 {summary['facts_extracted']} 条，"
                        f"待复核 {summary['review_items']} 条，余 {summary['pending']} 份。[[{report}]]",
                status="blocked" if summary["errors"] else "done", memory_repo=repo,
            )
        atomic_write_text(cache / "knowledge-maintenance.json",
                          json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        if summary["errors"]:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
