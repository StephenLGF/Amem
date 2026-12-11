"""Core storage for Obsidian shared memory, daily progress, search, promote, and hooks."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from amem.redact import redact_text

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore

DEFAULT_MEMORY_REPO = Path.home() / "agent-memory"
DAILY_READING = "## 看了什么"
DAILY_LEARNING = "## 学会了什么"

STATUS_CHECKBOX = {
    "done": "x",
    "doing": "/",
    "in_progress": "/",
    "todo": " ",
    "blocked": "!",
}


def resolve_memory_repo(memory_repo: Path | str | None = None) -> Path:
    raw = str(memory_repo).strip() if memory_repo else os.environ.get("AMEM_REPO", "").strip()
    if not raw:
        raw = os.environ.get("TB_MEMORY_REPO", "").strip() or str(DEFAULT_MEMORY_REPO)
    return Path(raw).expanduser().resolve()


def _lock_path_for(repo: Path) -> Path:
    # Keep lock file outside the git repo so git status never sees an untracked .lock.
    safe = re.sub(r"[^0-9A-Za-z._-]+", "_", str(repo.resolve())).strip("_")[-64:] or "default"
    return Path(tempfile.gettempdir()) / f"amem-{safe}.lock"


class _RepoLock:
    def __init__(self, repo: Path) -> None:
        self.path = _lock_path_for(repo)
        self.fd: int | None = None

    def __enter__(self) -> "_RepoLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        if fcntl is not None:
            fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc: object) -> None:
        if self.fd is not None:
            if fcntl is not None:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def project_slug(workspace: Any) -> str:
    if not workspace:
        return ""
    try:
        name = Path(str(workspace)).expanduser().name.strip()
    except OSError:
        return ""
    return "".join(ch if (ch.isalnum() or ch in "._-") else "-" for ch in name).strip("-.")


def one_line_summary(text: str, limit: int = 160) -> str:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    joined = " ".join(" ".join(lines[:3]).split())
    if len(joined) > limit:
        return joined[: limit - 1].rstrip() + "…"
    return joined


def _slugify(text: str, limit: int = 48) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "-", text.strip()).strip("-._")
    return (cleaned[:limit] or "note").strip("-._") or "note"


def _normalize_topic(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    if cleaned.endswith(".md"):
        cleaned = cleaned[:-3]
    cleaned = cleaned.strip("/")
    parts = [part for part in PurePosixPath(cleaned).parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ValueError(f"无效的 topic 路径: {raw}")
    if parts[0].startswith("."):
        raise ValueError(f"topic 不能指向隐藏目录: {raw}")
    return "/".join(parts)


def _today_str(date: str | None = None) -> str:
    if date and date.strip():
        value = date.strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError(f"日期格式必须为 YYYY-MM-DD: {value}")
        return value
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def daily_note_path(date: str | None = None, *, memory_repo: Path | str | None = None) -> Path:
    repo = resolve_memory_repo(memory_repo)
    return repo / "daily" / f"{_today_str(date)}.md"


def _default_daily_template(day: str) -> str:
    return (
        "---\n"
        f'date: "{day}"\n'
        "tags:\n"
        "  - daily\n"
        "---\n\n"
        f"# {day}\n\n"
        f"{DAILY_READING}\n\n"
        "## 今日进展与里程碑\n\n"
        f"{DAILY_LEARNING}\n\n"
        "## 代码改动与提交统计\n\n"
        "## 人机对话与产物\n\n"
        "## TB 子任务记录\n"
    )


def _upsert_section_block(
    text: str,
    section_heading: str,
    new_lines: list[str],
    match_tokens: tuple[str, ...] = (),
) -> tuple[str, bool]:
    """Insert or replace a bullet (plus its indented sub-bullets) under ``section_heading``."""
    lines = text.splitlines()
    heading_idx: int | None = None
    for idx, line in enumerate(lines):
        if line.strip() == section_heading:
            heading_idx = idx
            break
    if heading_idx is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(section_heading)
        lines.extend(new_lines)
        return "\n".join(lines).rstrip("\n") + "\n", False

    next_heading = len(lines)
    for idx in range(heading_idx + 1, len(lines)):
        if lines[idx].startswith("## "):
            next_heading = idx
            break

    if match_tokens:
        for idx in range(heading_idx + 1, next_heading):
            if lines[idx].startswith("- ") and any(token and token in lines[idx] for token in match_tokens):
                end_idx = idx + 1
                while end_idx < next_heading and lines[end_idx].startswith("  "):
                    end_idx += 1
                lines[idx:end_idx] = new_lines
                return "\n".join(lines).rstrip("\n") + "\n", True

    insert_at = next_heading
    while insert_at > heading_idx + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines[insert_at:insert_at] = new_lines
    after = insert_at + len(new_lines)
    if after < len(lines) and lines[after].startswith("## "):
        lines.insert(after, "")
    return "\n".join(lines).rstrip("\n") + "\n", False


def replace_daily_section(
    section_heading: str,
    body: str,
    *,
    date: str | None = None,
    memory_repo: Path | str | None = None,
    at_end: bool = False,
) -> Path:
    day = _today_str(date)
    repo = resolve_memory_repo(memory_repo)
    path = repo / "daily" / f"{day}.md"
    new_body_lines = [ln for ln in body.splitlines()] if body.strip() else []
    with _RepoLock(repo):
        existing = path.read_text(encoding="utf-8") if path.is_file() else _default_daily_template(day)
        lines = existing.splitlines()
        heading_idx = next((i for i, ln in enumerate(lines) if ln.strip() == section_heading), None)
        if at_end:
            if heading_idx is not None:
                next_heading = next((i for i in range(heading_idx + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
                del lines[heading_idx:next_heading]
            if new_body_lines:
                lines.extend(["", section_heading, "", *new_body_lines])
        elif heading_idx is None:
            if not new_body_lines:
                return path
            # Insert right after "## 今日进展与里程碑" if present, else append.
            milestone_idx = next((i for i, ln in enumerate(lines) if ln.strip() == "## 今日进展与里程碑"), None)
            if milestone_idx is not None:
                insert_at = next((i for i in range(milestone_idx + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
                block = [section_heading, *new_body_lines, ""]
                lines[insert_at:insert_at] = block
            else:
                if lines and lines[-1].strip():
                    lines.append("")
                lines.extend([section_heading, *new_body_lines])
        else:
            next_heading = next((i for i in range(heading_idx + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
            replacement = [*new_body_lines, ""] if next_heading < len(lines) else list(new_body_lines)
            lines[heading_idx + 1 : next_heading] = replacement
        atomic_write_text(path, "\n".join(lines).rstrip("\n") + "\n")
    return path


def _upsert_section_line(
    text: str,
    section_heading: str,
    new_line: str,
    match_tokens: tuple[str, ...] = (),
) -> tuple[str, bool]:
    lines = text.splitlines()
    heading_idx: int | None = None
    for idx, line in enumerate(lines):
        if line.strip() == section_heading:
            heading_idx = idx
            break
    if heading_idx is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(section_heading)
        lines.append(new_line)
        return "\n".join(lines).rstrip("\n") + "\n", False

    next_heading = len(lines)
    for idx in range(heading_idx + 1, len(lines)):
        if lines[idx].startswith("## "):
            next_heading = idx
            break

    if match_tokens:
        for idx in range(heading_idx + 1, next_heading):
            if any(token and token in lines[idx] for token in match_tokens):
                lines[idx] = new_line
                return "\n".join(lines).rstrip("\n") + "\n", True

    insert_at = next_heading
    while insert_at > heading_idx + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, new_line)
    if next_heading < len(lines) - 1 and lines[insert_at + 1].startswith("## "):
        lines.insert(insert_at + 1, "")
    return "\n".join(lines).rstrip("\n") + "\n", False


def _git_output(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _ensure_clean_git_repo(repo: Path, *, allow_dirty_prefixes: tuple[str, ...] = ("daily/",)) -> None:
    top = _git_output(repo, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != repo.resolve():
        raise ValueError(f"{repo} 不是独立的 Git 记忆仓库根目录，无法执行 --commit")
    status = _git_output(repo, "status", "--porcelain")
    if status.returncode != 0:
        raise ValueError(f"无法检查 {repo} 的 Git 状态: {status.stderr.strip()}")
    blocking: list[str] = []
    for raw_line in status.stdout.splitlines():
        if not raw_line.strip():
            continue
        rel = raw_line[3:].strip().strip('"')
        if allow_dirty_prefixes and any(rel.startswith(prefix) for prefix in allow_dirty_prefixes):
            continue
        blocking.append(raw_line)
    if blocking:
        raise ValueError(
            f"{repo} 存在未提交改动，按 Agent Memory Repo 规范拒绝自动提交：\n" + "\n".join(blocking)
        )


def _ensure_memory_index_link(memory_file: Path, topic_rel: str, label: str) -> bool:
    link_token = f"[[{topic_rel}]]"
    existing = memory_file.read_text(encoding="utf-8")
    if link_token in existing:
        return False
    bullet = f"- {link_token} · {label}"
    lines = existing.splitlines()
    if not any(line.strip() in {"## 索引", "## Index"} for line in lines):
        lines.extend(["", "## 索引", "", bullet])
    else:
        lines.append(bullet)
    atomic_write_text(memory_file, "\n".join(lines).rstrip("\n") + "\n")
    return True


def log_daily_progress(
    title: str,
    *,
    summary: str | None = None,
    project: str | None = None,
    workspace: str | None = None,
    status: str = "done",
    agent: str = "antigravity",
    source: str | None = None,
    key: str | None = None,
    date: str | None = None,
    memory_repo: Path | str | None = None,
) -> dict[str, Any]:
    clean_title = one_line_summary(redact_text(str(title or "").strip()), 100)
    if not clean_title:
        raise ValueError("title 不能为空")
    norm_status = str(status or "done").strip().lower()
    if norm_status not in STATUS_CHECKBOX:
        raise ValueError(f"status 必须是 {', '.join(STATUS_CHECKBOX)}")
    box = STATUS_CHECKBOX[norm_status]
    day = _today_str(date)
    now_hm = datetime.now().astimezone().strftime("%H:%M")
    repo = resolve_memory_repo(memory_repo)
    path = repo / "daily" / f"{day}.md"
    proj = project_slug(project) if project else project_slug(workspace)
    proj_prefix = f"**[[projects/{proj}]]** · " if proj else ""
    clean_summary = one_line_summary(redact_text(str(summary or "").strip()), 240) if summary else ""
    body = f"{clean_title} — {clean_summary}" if clean_summary else clean_title
    meta_bits = [f"{agent.strip() or 'agent'} · {now_hm}"]
    if norm_status in {"doing", "in_progress", "blocked"}:
        meta_bits.append(norm_status)
    if source and source.strip():
        meta_bits.append(redact_text(source.strip()))
    tag_key = f"key:{_slugify(key, 32)}" if key and key.strip() else ""
    if tag_key:
        meta_bits.append(tag_key)
    entry = f"- [{box}] {proj_prefix}{body} `[{'; '.join(meta_bits)}]`"

    with _RepoLock(repo):
        existing = path.read_text(encoding="utf-8") if path.is_file() else _default_daily_template(day)
        tokens = (tag_key,) if tag_key else ()
        updated_text, replaced = _upsert_section_line(existing, "## 今日进展与里程碑", entry, tokens)
        atomic_write_text(path, updated_text)
    return {
        "date": day,
        "path": str(path),
        "status": norm_status,
        "project": proj or None,
        "entry": entry,
        "updated_existing": replaced,
    }


def record_daily_activity(
    ref_id: str,
    summary: str,
    *,
    agent: str = "antigravity",
    project: str | None = None,
    workspace: str | None = None,
    link: str | None = None,
    status: str | None = None,
    details: list[str] | None = None,
    date: str | None = None,
    at_time: str | None = None,
    section: str | None = None,
    memory_repo: Path | str | None = None,
) -> dict[str, Any]:
    ref = str(ref_id or "").strip()
    if not ref:
        raise ValueError("ref_id 不能为空")
    day = _today_str(date)
    now_hm = at_time.strip() if (at_time and at_time.strip()) else datetime.now().astimezone().strftime("%H:%M")
    repo = resolve_memory_repo(memory_repo)
    path = repo / "daily" / f"{day}.md"
    proj = project_slug(project) if project else project_slug(workspace)
    clean_agent = agent.strip() or "agent"
    target_section = section or (
        "## TB 子任务记录" if (ref.startswith("task:") or clean_agent.startswith("tb/")) else "## 人机对话与产物"
    )
    clean_summary = one_line_summary(redact_text(str(summary or "").strip()), 420)
    if not clean_summary:
        clean_summary = "(无摘要)"
    parts = [f"`{now_hm}`", f"**{clean_agent}**"]
    if proj:
        parts.append(f"[[projects/{proj}]]")
    if link and link.strip():
        parts.append(link.strip())
    parts.append(clean_summary)
    if status and status.strip():
        parts.append(f"({status.strip()})")
    ref_marker = f"`[{ref}]`"
    entry = "- " + " · ".join(parts) + f" {ref_marker}"
    block_lines = [entry]
    for item in details or []:
        clean_detail = one_line_summary(redact_text(str(item or "").strip()), 420)
        if clean_detail:
            block_lines.append(f"  - {clean_detail}")

    with _RepoLock(repo):
        existing = path.read_text(encoding="utf-8") if path.is_file() else _default_daily_template(day)
        if target_section in {DAILY_READING, DAILY_LEARNING}:
            lines = existing.splitlines(keepends=True)
            if not any(line.strip() == target_section for line in lines):
                anchor = "## 今日进展与里程碑" if target_section == DAILY_READING else "## 交付物清单"
                insert_at = next((i for i, line in enumerate(lines) if line.strip() == anchor), None)
                if insert_at is None:
                    insert_at = next((i for i, line in enumerate(lines) if line.strip() == "## 会话正文时间线"), len(lines))
                if insert_at == len(lines) and lines and not lines[-1].endswith("\n"):
                    lines[-1] += "\n"
                lines.insert(insert_at, f"\n{target_section}\n\n")
                existing = "".join(lines)
        updated_text, replaced = _upsert_section_block(existing, target_section, block_lines, (ref_marker,))
        atomic_write_text(path, updated_text)
    return {
        "date": day,
        "path": str(path),
        "ref_id": ref,
        "section": target_section,
        "project": proj or None,
        "entry": "\n".join(block_lines),
        "updated_existing": replaced,
    }


def remember_fact(
    title: str,
    summary: str,
    *,
    topic: str | None = None,
    section: str | None = None,
    before: str | None = None,
    workspace: str | None = None,
    scope: str | None = None,
    agent: str = "antigravity",
    source: str | None = None,
    body: str | None = None,
    key: str | None = None,
    date: str | None = None,
    memory_repo: Path | str | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    repo = resolve_memory_repo(memory_repo)
    memory_file = repo / "MEMORY.md"
    if not memory_file.is_file():
        raise FileNotFoundError(f"未找到 Agent Memory Repo（缺少 {memory_file}）")
    if commit:
        _ensure_clean_git_repo(repo)

    clean_title = one_line_summary(redact_text(str(title or "").strip()), 80)
    clean_summary = one_line_summary(redact_text(str(summary or "").strip()), 240)
    clean_before = one_line_summary(redact_text(str(before or "").strip()), 140) if before else ""
    if not clean_title:
        raise ValueError("title 不能为空")
    if not clean_summary:
        raise ValueError("summary 不能为空")
    if clean_before:
        clean_summary = f"原认知：{clean_before} → 纠正/结论：{clean_summary}"

    proj = project_slug(workspace) if workspace else ""
    topic_rel = _normalize_topic(topic) if topic else (f"projects/{proj}" if proj else "general")
    topic_path = repo / f"{topic_rel}.md"
    today = _today_str(date)
    clean_agent = str(agent or "antigravity").strip()

    session_note_path: Path | None = None
    resolved_source = redact_text(source.strip()) if (source and source.strip()) else ""
    if body and body.strip():
        slug = _slugify(key or clean_title, 48)
        session_note_path = repo / "sessions" / f"{today}-{slug}.md"
        tags = ["agent/session", f"agent/{_slugify(clean_agent, 24)}"]
        if proj:
            tags.append(f"project/{proj}")
        note_lines = [
            "---",
            f"title: {json.dumps(clean_title, ensure_ascii=False)}",
            f"date: {json.dumps(today, ensure_ascii=False)}",
            f"agent: {json.dumps(clean_agent, ensure_ascii=False)}",
            "tags:",
            *[f"  - {t}" for t in tags],
            "---",
            "",
            f"# {clean_title}",
            "",
            f"> 关联：[[{topic_rel}]]",
            "",
            redact_text(body.strip()),
            "",
        ]
        atomic_write_text(session_note_path, "\n".join(note_lines))
        rel_stem = session_note_path.relative_to(repo).with_suffix("").as_posix()
        resolved_source = f"[[{rel_stem}]]" + (f" ({resolved_source})" if resolved_source else "")

    scope_text = one_line_summary(
        redact_text(scope.strip() if scope else (f"本地 {proj}" if proj else "全局")), 80
    )
    meta_parts: list[str] = []
    if resolved_source:
        meta_parts.append(f"source: {resolved_source}")
    meta_parts.append(f"agent: {clean_agent}")
    meta_parts.append(f"verified: {today}")
    meta_parts.append(f"added: {today}")
    meta_parts.append(f"scope: {scope_text}")
    entry = f"- **{clean_title}**：{clean_summary} [{'; '.join(meta_parts)}]"

    section_heading = ""
    if section and section.strip():
        raw_sec = one_line_summary(redact_text(section.strip().lstrip("# ").strip()), 80)
        if raw_sec:
            section_heading = f"## {raw_sec}"

    updated_existing = False
    title_marker = f"- **{clean_title}**："
    if topic_path.is_file():
        existing_text = topic_path.read_text(encoding="utf-8")
        if section_heading:
            updated_text, updated_existing = _upsert_section_block(
                existing_text,
                section_heading,
                [entry],
                (title_marker,),
            )
            atomic_write_text(topic_path, updated_text)
        else:
            lines = existing_text.splitlines()
            for idx, line in enumerate(lines):
                if line.startswith(title_marker):
                    lines[idx] = entry
                    updated_existing = True
                    break
            if not updated_existing:
                lines.append(entry)
            atomic_write_text(topic_path, "\n".join(lines).rstrip("\n") + "\n")
    else:
        name = PurePosixPath(topic_rel).name
        heading = name.upper() if len(name) <= 4 else name
        if section_heading:
            atomic_write_text(topic_path, f"# {heading}\n\n{section_heading}\n\n{entry}\n")
        else:
            atomic_write_text(topic_path, f"# {heading}\n\n{entry}\n")

    index_updated = _ensure_memory_index_link(memory_file, topic_rel, f"{PurePosixPath(topic_rel).name} 记忆")

    commit_sha: str | None = None
    if commit:
        staged = [str(topic_path.relative_to(repo))]
        if index_updated:
            staged.append("MEMORY.md")
        if session_note_path is not None:
            staged.append(str(session_note_path.relative_to(repo)))
        add_res = _git_output(repo, "add", "--", *staged)
        if add_res.returncode != 0:
            raise ValueError(f"git add 失败: {add_res.stderr.strip()}")
        commit_scope = proj or PurePosixPath(topic_rel).name
        commit_res = _git_output(repo, "commit", "-m", f"docs({commit_scope}): {clean_title}")
        if commit_res.returncode != 0:
            raise ValueError(f"git commit 失败: {commit_res.stderr.strip() or commit_res.stdout.strip()}")
        sha_res = _git_output(repo, "rev-parse", "--short", "HEAD")
        if sha_res.returncode == 0:
            commit_sha = sha_res.stdout.strip()

    daily_path = None
    if topic_rel == "learnings":
        activity = record_daily_activity(
            f"learn:{_slugify(key or clean_title, 80)}",
            f"{clean_title} · {clean_summary}",
            agent=clean_agent,
            workspace=workspace,
            link="[[learnings]]",
            details=[f"来源：{resolved_source}"] if resolved_source else None,
            section=DAILY_LEARNING,
            date=today,
            at_time="历史回填" if date and today != _today_str() else None,
            memory_repo=repo,
        )
        daily_path = activity["path"]
    return {
        "memory_repo": str(repo),
        "daily_path": daily_path,
        "topic": topic_rel,
        "topic_path": str(topic_path),
        "session_path": str(session_note_path) if session_note_path else None,
        "entry": entry,
        "updated_existing": updated_existing,
        "index_updated": index_updated,
        "committed": bool(commit_sha),
        "commit_sha": commit_sha,
    }


def promote_note(
    note_ref: str,
    *,
    summary: str | None = None,
    topic: str | None = None,
    scope: str | None = None,
    memory_repo: Path | str | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    """Promote any task/history note inside memory_repo into curated long-term memory."""
    repo = resolve_memory_repo(memory_repo)
    raw = note_ref.strip().strip("[]")
    candidates = [
        repo / f"{raw}.md",
        repo / raw,
        repo / "tasks" / f"{raw}.md",
    ]
    note_path = next((p for p in candidates if p.is_file()), None)
    if note_path is None:
        # Also allow matching by short ID under history/
        hits = list((repo / "history").rglob(f"*{raw}*.md")) if (repo / "history").is_dir() else []
        note_path = hits[0] if hits else None
    if note_path is None:
        raise FileNotFoundError(f"未找到可沉淀的笔记: {note_ref}")

    text = note_path.read_text(encoding="utf-8", errors="replace")
    title = next((ln.lstrip("# ").strip() for ln in text.splitlines() if ln.startswith("# ")), note_path.stem)
    ws_match = re.search(r'^workspace:\s*"?([^"\n]+)"?$', text, re.MULTILINE)
    workspace = ws_match.group(1).strip() if ws_match else None
    result_match = re.search(r"^## Result\s*\n+(.+?)(?:\n## |\Z)", text, re.MULTILINE | re.DOTALL)
    auto_summary = result_match.group(1).strip() if result_match else text
    rel_stem = note_path.resolve().relative_to(repo.resolve()).with_suffix("").as_posix()
    return remember_fact(
        title,
        summary if (summary and summary.strip()) else auto_summary,
        topic=topic,
        workspace=workspace,
        scope=scope,
        agent="promote",
        source=f"[[{rel_stem}]]",
        memory_repo=repo,
        commit=commit,
    )


def search_memory(
    *,
    query: str = "",
    workspace: str = "",
    scope: str = "all",
    limit: int = 15,
    memory_repo: Path | str | None = None,
) -> dict[str, Any]:
    norm_scope = str(scope or "all").strip().lower()
    if norm_scope not in {"all", "docs", "memory", "daily", "sessions", "history", "tasks"}:
        raise ValueError("scope 必须是 all、docs、memory、daily、sessions、history 或 tasks")
    repo = resolve_memory_repo(memory_repo)
    terms = [part.lower() for part in str(query or "").split() if part]
    ws_filter = str(workspace or "").strip().lower()
    ws_slug = project_slug(workspace).lower() if workspace else ""
    results: list[dict[str, Any]] = []

    def matches_ws(text_lower: str) -> bool:
        if not ws_filter:
            return True
        return ws_filter in text_lower or (bool(ws_slug) and ws_slug in text_lower)

    if norm_scope in {"all", "docs"} and len(results) < limit:
        from amem.docs_index import search_docs

        doc_hits = search_docs(
            query=query,
            project=ws_slug or ws_filter,
            limit=limit - len(results),
            memory_repo=repo,
        )
        for item in doc_hits["entries"]:
            hit: dict[str, Any] = {
                "kind": f"doc:{item['kind']}",
                "role": item.get("role", "output"),
                "source": "docs/INDEX.md",
                "entry": item["entry"],
                "path": item["path"],
            }
            if item.get("note_path"):
                hit["note_path"] = item["note_path"]
            results.append(hit)

    if norm_scope in {"all", "memory"} and repo.is_dir():
        curated_files: list[Path] = []
        if (repo / "MEMORY.md").is_file():
            curated_files.append(repo / "MEMORY.md")
        if (repo / "projects").is_dir():
            curated_files.extend(sorted((repo / "projects").rglob("*.md")))
        for md in sorted(repo.glob("*.md")):
            if md.name not in {"MEMORY.md", "AGENTS.md"} and md not in curated_files:
                curated_files.append(md)
        for md in curated_files:
            if len(results) >= limit:
                break
            rel = md.relative_to(repo).as_posix()
            for line in md.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if not stripped.startswith("- "):
                    continue
                lower = (rel + " " + stripped).lower()
                if not matches_ws(lower):
                    continue
                if terms and not all(term in lower for term in terms):
                    continue
                results.append({"kind": "memory", "source": rel, "entry": stripped, "path": str(md)})
                if len(results) >= limit:
                    break

    if norm_scope in {"all", "daily"} and (repo / "daily").is_dir() and len(results) < limit:
        for md in sorted((repo / "daily").glob("*.md"), reverse=True):
            if len(results) >= limit:
                break
            rel = md.relative_to(repo).as_posix()
            for line in md.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if not stripped.startswith("- "):
                    continue
                lower = (rel + " " + stripped).lower()
                if not matches_ws(lower):
                    continue
                if terms and not all(term in lower for term in terms):
                    continue
                results.append({"kind": "daily", "source": rel, "entry": stripped, "path": str(md)})
                if len(results) >= limit:
                    break

    if norm_scope in {"all", "sessions"} and (repo / "sessions").is_dir() and len(results) < limit:
        for md in sorted((repo / "sessions").glob("*.md"), reverse=True):
            if len(results) >= limit:
                break
            rel = md.relative_to(repo).as_posix()
            text = md.read_text(encoding="utf-8", errors="replace")
            lower = (rel + "\n" + text).lower()
            if not matches_ws(lower) or (terms and not all(term in lower for term in terms)):
                continue
            first_h1 = next((ln.lstrip("# ").strip() for ln in text.splitlines() if ln.startswith("# ")), md.stem)
            results.append({"kind": "session", "source": rel, "entry": first_h1, "path": str(md)})

    if norm_scope in {"all", "history"} and (repo / "history" / "INDEX.md").is_file() and len(results) < limit:
        hist_idx = repo / "history" / "INDEX.md"
        for line in hist_idx.read_text(encoding="utf-8", errors="replace").splitlines():
            if len(results) >= limit:
                break
            stripped = line.strip()
            if not stripped.startswith("- "):
                continue
            lower = stripped.lower()
            if not matches_ws(lower):
                continue
            match = re.search(r"\[\[(history/[^\]]+)\]\]", stripped)
            note_path = (repo / f"{match.group(1)}.md") if match else None
            if terms and not all(term in lower for term in terms):
                if not (note_path and note_path.is_file()):
                    continue
                body = note_path.read_text(encoding="utf-8", errors="replace").lower()
                if not all(term in body for term in terms):
                    continue
            results.append({
                "kind": "history",
                "source": match.group(1) if match else "history/INDEX.md",
                "entry": stripped,
                "path": str(note_path) if note_path and note_path.is_file() else str(hist_idx),
            })

    if norm_scope in {"all", "tasks"} and (repo / "tasks" / "INDEX.md").is_file() and len(results) < limit:
        tasks_idx = repo / "tasks" / "INDEX.md"
        lines = [
            ln.strip() for ln in tasks_idx.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip().startswith("- [[")
        ]
        for line in reversed(lines):
            if len(results) >= limit:
                break
            lower = line.lower()
            if not matches_ws(lower):
                continue
            end = line.find("]]")
            tid = line[4:end] if end > 4 else ""
            note_path = (repo / "tasks" / f"{tid}.md") if tid else None
            if terms and not all(term in lower for term in terms):
                if not (note_path and note_path.is_file()):
                    continue
                body = note_path.read_text(encoding="utf-8", errors="replace").lower()
                if not all(term in body for term in terms):
                    continue
            results.append({
                "kind": "task",
                "task_id": tid,
                "entry": line,
                "path": str(note_path) if note_path and note_path.is_file() else str(tasks_idx),
            })

    return {
        "scope": norm_scope,
        "memory_repo": str(repo),
        "count": len(results),
        "entries": results,
    }


def _extract_transcript_summary(transcript_path: str | None) -> str:
    if not transcript_path:
        return ""
    path = Path(transcript_path).expanduser()
    if not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > 32768:
                fh.seek(size - 32768)
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    for line in reversed(chunk.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("source") == "MODEL" and obj.get("type") == "PLANNER_RESPONSE":
            val = str(obj.get("content") or "").strip()
            if val:
                return one_line_summary(val, 180)
        for key in ("text", "response", "content", "message", "summary"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return one_line_summary(val, 180)
    return ""


def handle_agent_hook(
    hook_kind: str,
    raw_stdin: str,
    *,
    memory_repo: Path | str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if raw_stdin.strip():
        try:
            parsed = json.loads(raw_stdin)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            payload = {}

    if hook_kind == "antigravity-stop":
        conv_id = str(payload.get("conversationId") or "").strip()
        workspaces = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else []
        workspace = str(workspaces[0] if workspaces else (payload.get("cwd") or "")).strip()
        user_input = re.sub(r"</?USER_REQUEST>", "", str(payload.get("lastUserInput") or "")).strip()
        transcript_hint = _extract_transcript_summary(payload.get("transcriptPath"))
        if user_input and transcript_hint and transcript_hint not in user_input:
            summary = f"{one_line_summary(user_input, 120)} → {one_line_summary(transcript_hint, 180)}"
        else:
            summary = user_input or transcript_hint
        if conv_id and summary:
            short_id = conv_id[:8].lower()
            record_daily_activity(
                f"antigravity:{short_id}",
                summary,
                agent="antigravity",
                workspace=workspace or None,
                memory_repo=memory_repo,
            )
        return {"decision": "allow"}

    if hook_kind == "claude-stop":
        session_id = str(payload.get("session_id") or "").strip()
        workspace = str(payload.get("cwd") or "").strip()
        summary = _extract_transcript_summary(payload.get("transcript_path")) or str(payload.get("last_assistant_message") or "").strip()
        if session_id and summary:
            record_daily_activity(
                f"claude:{session_id[:8].lower()}",
                summary,
                agent="claude",
                workspace=workspace or None,
                memory_repo=memory_repo,
            )
        return {}

    if hook_kind == "codex-notify":
        thread_id = str(payload.get("thread-id") or payload.get("thread_id") or "").strip()
        workspace = str(payload.get("cwd") or "").strip()
        msgs = payload.get("input-messages") if isinstance(payload.get("input-messages"), list) else []
        last_input = str(msgs[-1] if msgs else "").strip()
        last_reply = str(payload.get("last-assistant-message") or "").strip()
        summary = f"{one_line_summary(last_input, 120)} → {one_line_summary(last_reply, 180)}" if (last_input and last_reply) else (last_input or last_reply)
        if thread_id and summary:
            record_daily_activity(
                f"codex:{thread_id[:8].lower()}",
                summary,
                agent="codex",
                workspace=workspace or None,
                memory_repo=memory_repo,
            )
        return {}

    raise ValueError(f"未知的 hook 类型: {hook_kind}")
