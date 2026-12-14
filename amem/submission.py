"""Unified, validated agent submission entry for the shared memory vault.

Every agent write goes through one JSON object and one schema.  Validation happens
before any storage call, so an invalid request cannot leave a partial note behind.
Direct event and asset submissions retain their existing writers. Reusable
conclusions and explicitly inferred material go to the prepared stage.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from amem.docs_index import DOC_KINDS
from amem.store import (
    log_daily_progress,
    resolve_memory_repo,
)

SUBMISSION_KINDS = ("daily", "doc", "learn", "remember")
DAILY_STATUSES = ("done", "doing", "blocked")
DOC_ROLES = ("output", "prd", "ref")
EVIDENCE_TYPES = ("commit", "doc", "pr", "session", "task", "file")

_COMMON_FIELDS = (
    "kind",
    "agent",
    "project",
    "key",
    "title",
    "summary",
    "evidence",
    "source",
    "workspace",
    "claim_kind",
)
_KIND_FIELDS = {
    "daily": ("status", "date", "priority"),
    "doc": ("location", "role", "doc_kind", "body", "aliases", "extra_links", "commit"),
    "learn": ("before", "section", "date", "body", "scope", "commit"),
    "remember": ("section", "before", "body", "scope", "commit"),
}
_REQUIRED_COMMON = ("kind", "agent", "project", "key", "title", "summary", "evidence")
_REQUIRED_KIND = {
    "daily": ("status",),
    "doc": ("location", "role"),
    "learn": ("before",),
    "remember": ("section",),
}

_BASE_EXAMPLE: dict[str, Any] = {
    "kind": "daily",
    "agent": "codex",
    "project": "amem",
    "key": "submit-contract",
    "title": "统一 Agent 提交入口",
    "summary": "新增共享 schema 校验并复用现有存储",
    "status": "done",
    "evidence": [{"type": "commit", "ref": "1234567890abcdef1234567890abcdef12345678"}],
}
_KIND_EXAMPLES: dict[str, dict[str, Any]] = {
    "daily": _BASE_EXAMPLE,
    "doc": {
        "kind": "doc",
        "agent": "codex",
        "project": "amem",
        "key": "prd-submit-contract",
        "title": "统一提交协议 PRD",
        "summary": "PRD 的结构化要点已归档",
        "location": "https://example.feishu.cn/docx/<token>",
        "role": "prd",
        "body": "## 核心诉求\n- Agent 统一走 amem submit\n- 校验失败不落盘",
        "evidence": [{"type": "doc", "ref": "https://example.feishu.cn/docx/<token>"}],
    },
    "learn": {
        "kind": "learn",
        "agent": "codex",
        "project": "amem",
        "key": "learn-submit-contract",
        "title": "提交前先校验",
        "summary": "所有 Agent 写入共用一套 schema，校验后再调用存储",
        "before": "每个 Agent 自己拼参数直接写文件",
        "section": "工程实践与协作纠偏",
        "evidence": [{"type": "task", "ref": "tb-submission-contract"}],
    },
    "remember": {
        "kind": "remember",
        "agent": "codex",
        "project": "amem",
        "key": "remember-submit-contract",
        "title": "统一写入入口",
        "summary": "Agent 日常写入使用 memory_submit / amem submit",
        "section": "提交与校验",
        "evidence": [{"type": "file", "ref": "amem/submission.py"}],
    },
}

_EVIDENCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["type", "ref"],
    "additionalProperties": False,
    "properties": {
        "type": {
            "type": "string",
            "enum": list(EVIDENCE_TYPES),
            "description": "证据类型：commit/doc/pr/session/task/file。",
        },
        "ref": {
            "type": "string",
            "minLength": 1,
            "description": "可追溯引用：commit SHA、文档/PR URL、会话 ID、任务 ID 或文件路径。",
        },
    },
}

SUBMISSION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": list(_REQUIRED_COMMON),
    "properties": {
        "kind": {
            "type": "string",
            "enum": list(SUBMISSION_KINDS),
            "description": "提交类型：daily=日报，doc=文档/PRD，learn=认知纠偏，remember=项目知识。",
        },
        "agent": {"type": "string", "minLength": 1, "description": "提交 Agent，如 codex/claude/antigravity/dsh。"},
        "project": {"type": "string", "minLength": 1, "description": "项目名或工作区路径。"},
        "key": {"type": "string", "minLength": 1, "description": "稳定 key；同一 key 原地更新。"},
        "title": {"type": "string", "minLength": 1},
        "summary": {"type": "string", "minLength": 1},
        "evidence": {
            "type": "array",
            "minItems": 1,
            "description": "至少一条可追溯证据，如 [{\"type\":\"commit\",\"ref\":\"<sha>\"}]。",
            "items": _EVIDENCE_SCHEMA,
        },
        "source": {"type": "string", "description": "可选来源说明（讨论、评审、排查记录等）。"},
        "workspace": {"type": "string", "description": "可选工作区路径。"},
        "claim_kind": {
            "type": "string",
            "enum": ["inferred"],
            "description": "仅可声明 inferred，强制暂存；不提供自声明的正式准入。",
        },
        "priority": {"type":"string", "enum":["normal","high"],
                     "description":"daily 对话收录优先级，high 需附 session 证据。"},
        "status": {
            "type": "string",
            "enum": list(DAILY_STATUSES),
            "description": "daily 必填：done/doing/blocked。",
        },
        "date": {"type": "string", "description": "daily/learn 可选：YYYY-MM-DD，默认今天。"},
        "location": {"type": "string", "minLength": 1, "description": "doc 必填：URL 或本地路径。"},
        "role": {
            "type": "string",
            "enum": list(DOC_ROLES),
            "description": "doc 必填：output/prd/ref；prd/ref 需要结构化 body。",
        },
        "doc_kind": {
            "type": "string",
            "enum": ["auto", *DOC_KINDS],
            "description": "doc 可选：文档类型，默认 auto。",
        },
        "aliases": {
            "oneOf": [
                {"type": "string"},
                {"type": "array", "items": {"type": "string"}},
            ],
            "description": "doc 可选：逗号分隔或字符串数组形式的检索别名。",
        },
        "extra_links": {
            "type": "array",
            "items": {"type": "string"},
            "description": "doc 可选：附加链接。",
        },
        "before": {
            "type": "string",
            "minLength": 1,
            "description": "learn 必填、remember 可选：被纠正前的原认知。",
        },
        "section": {
            "type": "string",
            "minLength": 1,
            "description": "remember 必填、learn 可选：功能模块/学习分类标题。",
        },
        "scope": {"type": "string", "description": "learn/remember 可选：适用范围。"},
        "body": {"type": "string", "description": "doc/learn/remember 可选：结构化 Markdown 要点。"},
        "commit": {"type": "boolean", "default": False, "description": "doc/learn/remember 可选：写后 Git commit。"},
    },
    "allOf": [
        {
            "if": {"properties": {"kind": {"const": "daily"}}, "required": ["kind"]},
            "then": {"required": ["status"]},
        },
        {
            "if": {"properties": {"kind": {"const": "doc"}}, "required": ["kind"]},
            "then": {"required": ["location", "role"]},
        },
        {
            "if": {"properties": {"kind": {"const": "learn"}}, "required": ["kind"]},
            "then": {"required": ["before"]},
        },
        {
            "if": {"properties": {"kind": {"const": "remember"}}, "required": ["kind"]},
            "then": {"required": ["section"]},
        },
    ],
}


class SubmissionError(ValueError):
    """A schema error carrying field-level messages and a copyable example."""

    def __init__(self, errors: list[str], example: dict[str, Any] | None = None) -> None:
        self.errors = list(errors)
        self.example = example or _KIND_EXAMPLES["daily"]
        message = "提交校验失败：" + "；".join(self.errors)
        message += "。示例：" + json.dumps(self.example, ensure_ascii=False)
        super().__init__(message)

    def payload(self) -> dict[str, Any]:
        return {"error": "提交校验失败", "errors": self.errors, "example": self.example}


def example_for(kind: str) -> dict[str, Any]:
    """Return a valid, copyable JSON example for one submission kind."""
    return dict(_KIND_EXAMPLES.get(str(kind or "").strip().lower(), _BASE_EXAMPLE))


def _example_text(kind: str) -> str:
    return json.dumps(example_for(kind), ensure_ascii=False)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _require_text(payload: dict[str, Any], field: str, kind: str, errors: list[str]) -> str:
    value = payload.get(field)
    if field not in payload:
        errors.append(f"缺少必填字段 {field}（示例：{_example_text(kind)}）")
        return ""
    if not isinstance(value, str) or not value.strip():
        errors.append(f"字段 {field} 必须是非空字符串（示例：{_example_text(kind)}）")
        return ""
    return value.strip()


def _validate_date(value: Any, field: str, kind: str, errors: list[str]) -> str:
    text = _text(value)
    if not text:
        errors.append(f"字段 {field} 必须是非空 YYYY-MM-DD（示例：{_example_text(kind)}）")
        return ""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        errors.append(f"字段 {field} 格式必须为 YYYY-MM-DD（示例：{_example_text(kind)}）")
        return ""
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        errors.append(f"字段 {field} 不是有效日期（示例：{_example_text(kind)}）")
        return ""
    return text


def validate_submission(payload: Any) -> dict[str, Any]:
    """Validate one unified submission object and return its normalized form.

    All errors are collected before raising so callers can show every bad field.
    No storage function is called here.
    """
    if not isinstance(payload, dict):
        raise SubmissionError(["提交内容必须是 JSON 对象"], _KIND_EXAMPLES["daily"])

    errors: list[str] = []
    kind_value = payload.get("kind")
    kind = kind_value.strip().lower() if isinstance(kind_value, str) else ""
    if not kind:
        errors.append(f"缺少必填字段 kind（示例：{_example_text('daily')}）")
    elif kind not in SUBMISSION_KINDS:
        errors.append(
            f"字段 kind 必须是 {'/'.join(SUBMISSION_KINDS)} 之一（示例：{_example_text('daily')}）"
        )

    allowed = set(_COMMON_FIELDS)
    if kind in _KIND_FIELDS:
        allowed.update(_KIND_FIELDS[kind])
    unknown = sorted(str(field) for field in payload if field not in allowed)
    for field in unknown:
        errors.append(
            f"未知字段 {field}；{kind or '该类型'} 允许字段：{', '.join(sorted(allowed))}"
            f"（示例：{_example_text(kind or 'daily')}）"
        )

    normalized: dict[str, Any] = {}
    for field in _REQUIRED_COMMON:
        if field in {"kind", "evidence"}:
            continue
        normalized[field] = _require_text(payload, field, kind or "daily", errors)
    if kind:
        normalized["kind"] = kind

    if "claim_kind" in payload:
        if payload["claim_kind"] == "inferred":
            normalized["claim_kind"] = "inferred"
        else:
            errors.append("字段 claim_kind 仅允许 inferred（只降级为预备候选）")

    required_kind = _REQUIRED_KIND.get(kind, ())
    for field in required_kind:
        if field == "status":
            status = payload.get("status")
            if "status" not in payload:
                errors.append(f"缺少 daily 必填字段 status（示例：{_example_text('daily')}）")
            elif not isinstance(status, str) or status.strip().lower() not in DAILY_STATUSES:
                errors.append(
                    f"字段 status 必须是 {'/'.join(DAILY_STATUSES)} 之一（示例：{_example_text('daily')}）"
                )
            else:
                normalized["status"] = status.strip().lower()
        else:
            normalized[field] = _require_text(payload, field, kind, errors)

    if kind == "doc":
        role = payload.get("role")
        if isinstance(role, str):
            normalized["role"] = role.strip().lower()
        if isinstance(normalized.get("role"), str) and normalized["role"] not in DOC_ROLES:
            errors.append(
                f"字段 role 必须是 {'/'.join(DOC_ROLES)} 之一（示例：{_example_text('doc')}）"
            )
    if kind in {"doc", "learn", "remember"}:
        body_value = payload.get("body")
        if body_value is not None:
            if not isinstance(body_value, str) or not body_value.strip():
                errors.append(f"字段 body 必须是非空字符串（示例：{_example_text(kind)}）")
            else:
                normalized["body"] = body_value.strip()
        if kind == "doc" and normalized.get("role") in {"prd", "ref"} and not normalized.get("body"):
            errors.append(
                "doc 的 role 为 prd/ref 时必须提供结构化要点 body（示例："
                + _example_text("doc")
                + "）"
            )
    if kind in {"learn", "remember"}:
        section = payload.get("section")
        if section is not None:
            if not isinstance(section, str) or not section.strip():
                errors.append(f"字段 section 必须是非空字符串（示例：{_example_text(kind)}）")
            else:
                normalized["section"] = section.strip()
        before = payload.get("before")
        if before is not None:
            if not isinstance(before, str) or not before.strip():
                errors.append(f"字段 before 必须是非空字符串（示例：{_example_text(kind)}）")
            else:
                normalized["before"] = before.strip()
    if kind == "remember" and not normalized.get("section"):
        if not any("section" in error for error in errors):
            errors.append(f"缺少 remember 必填字段 section（示例：{_example_text('remember')}）")
    if kind == "learn" and not normalized.get("before"):
        # A missing before already produced a field error; keep one clear message.
        if not any("before" in error for error in errors):
            errors.append(f"缺少 learn 必填字段 before（示例：{_example_text('learn')}）")

    evidence_value = payload.get("evidence")
    evidence: list[dict[str, str]] = []
    if "evidence" not in payload:
        errors.append(f"缺少必填字段 evidence（示例：{_example_text(kind or 'daily')}）")
    elif not isinstance(evidence_value, list) or not evidence_value:
        errors.append(f"字段 evidence 必须至少包含一条证据（示例：{_example_text(kind or 'daily')}）")
    else:
        for index, item in enumerate(evidence_value):
            prefix = f"evidence[{index}]"
            if not isinstance(item, dict):
                errors.append(f"字段 {prefix} 必须是对象 {{type,ref}}（示例：{_example_text(kind or 'daily')}）")
                continue
            extra = sorted(str(field) for field in item if field not in {"type", "ref"})
            if extra:
                errors.append(
                    f"字段 {prefix} 存在未知字段 {', '.join(extra)}；只允许 type/ref"
                    f"（示例：{_example_text(kind or 'daily')}）"
                )
            ev_type = item.get("type")
            if not isinstance(ev_type, str) or ev_type.strip() not in EVIDENCE_TYPES:
                errors.append(
                    f"字段 {prefix}.type 必须是 {'/'.join(EVIDENCE_TYPES)} 之一"
                    f"（示例：{_example_text(kind or 'daily')}）"
                )
                ev_type = ""
            else:
                ev_type = ev_type.strip()
            ev_ref = item.get("ref")
            if not isinstance(ev_ref, str) or not ev_ref.strip():
                errors.append(
                    f"字段 {prefix}.ref 必须是非空字符串（示例：{_example_text(kind or 'daily')}）"
                )
            elif ev_type:
                evidence.append({"type": ev_type, "ref": ev_ref.strip()})

    if kind in {"daily", "learn"}:
        date_value = payload.get("date")
        if date_value is not None:
            date_text = _validate_date(date_value, "date", kind, errors)
            if date_text:
                normalized["date"] = date_text
    if kind == "doc":
        doc_kind = payload.get("doc_kind")
        if doc_kind is not None:
            if not isinstance(doc_kind, str) or doc_kind.strip().lower() not in {"auto", *DOC_KINDS}:
                errors.append(
                    f"字段 doc_kind 必须是 auto/{'/'.join(DOC_KINDS)} 之一（示例：{_example_text('doc')}）"
                )
            else:
                normalized["doc_kind"] = doc_kind.strip().lower()
        aliases = payload.get("aliases")
        if aliases is not None:
            if isinstance(aliases, str):
                normalized["aliases"] = aliases.strip()
            elif isinstance(aliases, list) and all(isinstance(alias, str) for alias in aliases):
                normalized["aliases"] = ", ".join(alias.strip() for alias in aliases if alias.strip())
            else:
                errors.append(
                    f"字段 aliases 必须是字符串或字符串数组（示例：{_example_text('doc')}）"
                )
        extra_links = payload.get("extra_links")
        if extra_links is not None:
            if isinstance(extra_links, list) and all(isinstance(link, str) for link in extra_links):
                normalized["extra_links"] = [link.strip() for link in extra_links if link.strip()]
            else:
                errors.append(
                    f"字段 extra_links 必须是字符串数组（示例：{_example_text('doc')}）"
                )
    if "source" in payload:
        source = payload.get("source")
        if not isinstance(source, str):
            errors.append(f"字段 source 必须是字符串（示例：{_example_text(kind or 'daily')}）")
        else:
            normalized["source"] = source.strip()
    if "workspace" in payload:
        workspace = payload.get("workspace")
        if not isinstance(workspace, str):
            errors.append(f"字段 workspace 必须是字符串（示例：{_example_text(kind or 'daily')}）")
        else:
            normalized["workspace"] = workspace.strip()
    if kind in {"learn", "remember"}:
        scope = payload.get("scope")
        if scope is not None:
            if not isinstance(scope, str):
                errors.append(f"字段 scope 必须是字符串（示例：{_example_text(kind)}）")
            else:
                normalized["scope"] = scope.strip()
    if kind in {"doc", "learn", "remember"}:
        commit = payload.get("commit")
        if commit is not None:
            if type(commit) is not bool:
                errors.append(f"字段 commit 必须是布尔值（示例：{_example_text(kind)}）")
            else:
                normalized["commit"] = commit
        else:
            normalized["commit"] = False

    if kind == "daily" and "priority" in payload:
        priority = payload["priority"]
        if priority not in ("normal", "high"):
            errors.append("priority 仅支持 normal 或 high")
        elif priority == "high" and not any(e["type"] == "session" for e in evidence):
            errors.append("高优对话必须附 session 证据")
        else:
            normalized["priority"] = priority

    if errors:
        raise SubmissionError(errors, example_for(kind or "daily"))
    normalized["evidence"] = evidence
    return normalized


def _source_with_evidence(source: str | None, evidence: list[dict[str, str]]) -> str:
    evidence_text = "证据：" + "；".join(f"{item['type']}={item['ref']}" for item in evidence)
    if source and source.strip():
        return f"{evidence_text}；来源：{source.strip()}"
    return evidence_text


def _body_with_evidence(body: str | None, evidence: list[dict[str, str]]) -> str | None:
    if not body or not body.strip():
        return None
    lines = [f"- `{item['type']}` · {item['ref']}" for item in evidence]
    return body.strip() + "\n\n## 证据\n\n" + "\n".join(lines)


def submit_memory(payload: Any, *, memory_repo: Path | str | None = None) -> dict[str, Any]:
    """Validate and route one agent submission to its permitted storage tier."""
    normalized = validate_submission(payload)
    kind = normalized["kind"]
    repo = resolve_memory_repo(memory_repo)
    if kind in {"learn", "remember"} or normalized.get("claim_kind") == "inferred":
        from amem.candidate_stage import stage_submission

        # A legacy commit request cannot commit or formally admit a staged fact.
        prepared = {name: value for name, value in normalized.items() if name != "commit"}
        return stage_submission(repo, prepared)

    source = _source_with_evidence(normalized.get("source"), normalized["evidence"])
    body = _body_with_evidence(normalized.get("body"), normalized["evidence"])
    agent = normalized["agent"]
    project = normalized["project"]
    key = normalized["key"]
    title = normalized["title"]
    summary = normalized["summary"]
    workspace = normalized.get("workspace") or None
    commit = bool(normalized.get("commit", False))

    priority = normalized.get("priority", "normal")
    intake = {}
    if priority == "high":
        from amem.knowledge import ingest_session
        from amem.confirmations import apply_reply
        refs = [e["ref"] for e in normalized["evidence"] if e["type"] == "session"]
        if any(ref.startswith("confirmation/") for ref in refs):
            if (agent != "openclaw" or len(refs) != 1
                    or not re.fullmatch(r"confirmation/[0-9a-f]{32}", refs[0])):
                raise ValueError("无法匹配确认对话")
            choice = {"旧":"old", "新":"new", "并存":"both"}.get(summary)
            ack = apply_reply(repo, {"id": refs[0].split("/")[1], "choice":choice})
            intake["pending"] = ack["pending"]
            summary = "用户确认：" + summary + ("（其余关联项待复核）" if ack["pending"] else "")
        else:
            intake["session"] = ingest_session(repo, agent, project, key, title, summary, refs)
        intake["priority"] = priority

    if kind == "daily":
        result = log_daily_progress(
            title,
            summary=summary,
            project=project,
            workspace=workspace,
            status=normalized["status"],
            agent=agent,
            source=source,
            key=key,
            date=normalized.get("date"),
            memory_repo=repo,
        )
    elif kind == "doc":
        from amem.docs_index import register_doc

        result = register_doc(
            title,
            normalized["location"],
            kind=normalized.get("doc_kind", "auto"),
            role=normalized["role"],
            summary=summary,
            body=body,
            aliases=normalized.get("aliases"),
            project=project,
            workspace=workspace,
            source=source,
            extra_links=normalized.get("extra_links"),
            key=key,
            agent=agent,
            memory_repo=repo,
            commit=commit,
        )
    merged = dict(result)
    merged.update(intake)
    merged["submission_kind"] = kind
    merged["submitted_key"] = key
    merged["evidence"] = normalized["evidence"]
    from amem.pipeline_log import record_event
    record_event(repo, "submit", agent=agent, project=project, source=f"{kind}:{project}:{key}",
                 source_day=normalized.get("date", ""), backend="manual",
                 outcome="direct_written", count=1)
    return merged
