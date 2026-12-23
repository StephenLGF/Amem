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
    # 写入锁：受管记忆文件由 amem 登记基线并回设只读。
    # 锁出错绝不中断业务写入，但必须告警，避免"静默失锁"。
    try:
        from amem.lock import record_write_for_path

        record_write_for_path(path)
    except Exception as exc:  # noqa: BLE001 - 锁不是写入的前置条件
        import sys

        print(f"amem(lock): 登记 {path} 失败：{exc}", file=sys.stderr)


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


def _git_relative_path(repo: Path, path: Path | str) -> str:
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = repo / candidate
    try:
        rel = candidate.resolve().relative_to(repo.resolve())
    except ValueError as exc:
        raise ValueError(f"提交目标不在 {repo} 内: {path}") from exc
    return rel.as_posix()


def _require_git_repo_root(repo: Path) -> None:
    top = _git_output(repo, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip() or Path(top.stdout.strip()).resolve() != repo.resolve():
        raise ValueError(f"{repo} 不是独立的 Git 记忆仓库根目录，无法执行 --commit")


def _ensure_commit_targets_clean(repo: Path, targets: list[Path | str] | tuple[Path | str, ...]) -> list[str]:
    """Refuse to overwrite any target that already has uncommitted Git content.

    Unrelated staged/unstaged/untracked files are deliberately ignored: only paths this
    invocation will actually write are checked. Callers must run this before any write.
    """
    _require_git_repo_root(repo)
    rels = list(dict.fromkeys(_git_relative_path(repo, target) for target in targets))
    dirty: list[str] = []
    for rel in rels:
        status = _git_output(repo, "status", "--porcelain=v1", "--untracked-files=all", "--", rel)
        if status.returncode != 0:
            raise ValueError(f"无法检查 {repo} 的 Git 状态: {status.stderr.strip()}")
        if status.stdout.strip():
            dirty.append(rel)
    if dirty:
        raise ValueError(
            "以下目标文件已有未提交改动，拒绝覆盖：\n" + "\n".join(f"- {rel}" for rel in dirty)
        )
    return rels


def _restore_target_index(repo: Path, rels: list[str]) -> None:
    """Best-effort removal of our staging, leaving pre-existing index entries untouched."""
    if not rels:
        return
    head = _git_output(repo, "rev-parse", "--verify", "HEAD")
    if head.returncode == 0:
        _git_output(repo, "reset", "-q", "HEAD", "--", *rels)
    else:
        _git_output(repo, "rm", "--cached", "-q", "--ignore-unmatch", "--", *rels)


def _commit_target_paths(repo: Path, targets: list[Path | str] | tuple[Path | str, ...], message: str) -> str | None:
    """Commit only ``targets``, preserving all unrelated index/working-tree state.

    A partial ``git commit -- <paths>`` is used so pre-existing staged files never
    enter the commit. If there is nothing committable for the targets, no index
    operation is performed and ``None`` is returned.
    """
    rels = list(dict.fromkeys(_git_relative_path(repo, target) for target in targets))
    if not rels:
        return None
    status = _git_output(repo, "status", "--porcelain=v1", "--untracked-files=all", "--", *rels)
    if status.returncode != 0:
        raise ValueError(f"无法检查 {repo} 的 Git 状态: {status.stderr.strip()}")
    if not status.stdout.strip():
        return None

    add_res = _git_output(repo, "add", "--", *rels)
    if add_res.returncode != 0:
        _restore_target_index(repo, rels)
        raise ValueError(f"git add 失败: {add_res.stderr.strip()}")
    commit_res = _git_output(repo, "commit", "-m", message, "--", *rels)
    if commit_res.returncode != 0:
        _restore_target_index(repo, rels)
        raise ValueError(f"git commit 失败: {commit_res.stderr.strip() or commit_res.stdout.strip()}")
    sha_res = _git_output(repo, "rev-parse", "--short", "HEAD")
    return sha_res.stdout.strip() if sha_res.returncode == 0 else None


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
    from amem.pipeline_log import record_event
    record_event(repo, "admit", agent=agent, project=proj or "", source=f"daily:{day}:{tag_key}",
                 source_day=day, backend="manual", outcome="direct_written", count=1)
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
    session_note_text: str | None = None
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
        session_note_text = "\n".join(note_lines)
        rel_stem = session_note_path.relative_to(repo).with_suffix("").as_posix()
        resolved_source = f"[[{rel_stem}]]" + (f" ({resolved_source})" if resolved_source else "")

    scope_text = one_line_summary(
        redact_text(scope.strip() if scope else (f"本地 {proj}" if proj else "全局")), 80
    )
    stable_key = f"key:{_slugify(key, 40)}" if (key and key.strip()) else ""
    meta_parts: list[str] = []
    if resolved_source:
        meta_parts.append(f"source: {resolved_source}")
    meta_parts.append(f"agent: {clean_agent}")
    meta_parts.append(f"verified: {today}")
    meta_parts.append(f"added: {today}")
    meta_parts.append(f"scope: {scope_text}")
    if stable_key:
        meta_parts.append(stable_key)
    entry = f"- **{clean_title}**：{clean_summary} [{'; '.join(meta_parts)}]"

    section_heading = ""
    if section and section.strip():
        raw_sec = one_line_summary(redact_text(section.strip().lstrip("# ").strip()), 80)
        if raw_sec:
            section_heading = f"## {raw_sec}"

    updated_existing = False
    title_marker = f"- **{clean_title}**："
    match_tokens = tuple(t for t in (title_marker, stable_key) if t)
    commit_sha: str | None = None
    with _RepoLock(repo):
        if commit:
            targets: list[Path] = [topic_path]
            if session_note_text is not None and session_note_path is not None:
                targets.append(session_note_path)
            if f"[[{topic_rel}]]" not in memory_file.read_text(encoding="utf-8"):
                targets.append(memory_file)
            _ensure_commit_targets_clean(repo, targets)

        if session_note_text is not None and session_note_path is not None:
            atomic_write_text(session_note_path, session_note_text)
        if topic_path.is_file():
            existing_text = topic_path.read_text(encoding="utf-8")
            if section_heading:
                updated_text, updated_existing = _upsert_section_block(
                    existing_text,
                    section_heading,
                    [entry],
                    match_tokens,
                )
                atomic_write_text(topic_path, updated_text)
            else:
                lines = existing_text.splitlines()
                for idx, line in enumerate(lines):
                    if line.startswith(title_marker) or (stable_key and stable_key in line):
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

        if commit:
            committed_paths: list[Path] = [topic_path]
            if index_updated:
                committed_paths.append(memory_file)
            if session_note_path is not None:
                committed_paths.append(session_note_path)
            commit_scope = proj or PurePosixPath(topic_rel).name
            commit_sha = _commit_target_paths(repo, committed_paths, f"docs({commit_scope}): {clean_title}")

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


# Chinese questions rarely contain spaces, so exact substring matching misses them.
# These are generic question/function words only: never business names or aliases.
_QUERY_FILLERS = (
    "其他页面", "明显差距", "我之前", "我们之前", "我上次", "我们上次", "以前", "之前", "上次", "当时", "后来",
    "最近", "现在", "目前", "请问", "请帮我", "帮我", "帮忙", "麻烦", "我想", "想知道",
    "告诉我", "想问", "问一下", "是怎么", "怎么", "怎样", "如何", "为什么", "是什么",
    "什么", "哪些", "哪个", "有没有", "是否", "能否", "可以", "做过", "干过", "弄过",
    "处理过", "处理", "解决", "查看", "看过", "记得", "相关", "关于", "有关", "方面",
    "内容", "情况", "信息", "东西", "事情", "工作", "项目", "文档", "记录",
)
_QUERY_STOP_CHARS = frozenset(
    "的了吗呢吧啊呀哦嘛么什是我你他她它们这那哪请帮想怎如何啥与和及或在有会就都也还很太着过把被给对从到中上里个些之其"
)
_QUERY_WEAK_TERMS = frozenset({
    "处理", "解决", "问题", "使用", "进行", "需要", "相关", "内容", "情况", "工作",
    "项目", "文档", "记录", "信息", "功能", "方法", "方式", "时候", "东西", "事情",
    "操作", "查看", "检查", "做过", "看过",
})
_KIND_BOOST = {"fact": 0.35, "memory": 0.18, "history": 0.16, "task": 0.09, "session": 0.06, "daily": 0.04}
_KIND_ORDER = {"fact": -1, "memory": 0, "history": 1, "task": 2, "session": 3, "daily": 4}


def _query_lexical_terms(query: str) -> list[str]:
    """Extract content-bearing Chinese/ASCII terms from a natural-language question."""
    text = str(query or "").casefold()
    if not text.strip():
        return []
    text = re.sub(r"[\s?？!！。，,、；;：:（）()\[\]【】{}<>《》\"'“”‘’…·/\\|]+", " ", text)
    for filler in sorted(_QUERY_FILLERS, key=len, reverse=True):
        if filler in text:
            text = text.replace(filler, " ")
    # Replace grammatical particles rather than deleting them, so "A的B" stays two concepts.
    text = "".join(" " if ch in _QUERY_STOP_CHARS else ch for ch in text)
    terms: list[str] = []
    for chunk in re.findall(r"[a-z0-9][a-z0-9_.+\-]*|[\u4e00-\u9fff]+", text):
        chunk = chunk.strip("._-+")
        if len(chunk) >= 2 and chunk not in _QUERY_WEAK_TERMS:
            terms.append(chunk)
    return list(dict.fromkeys(terms))


def _longest_common_substring(term: str, haystack: str) -> int:
    """Return the longest (>=3 chars) shared substring, capped for predictable cost."""
    for size in range(min(len(term), 24), 2, -1):
        for start in range(len(term) - size + 1):
            if term[start:start + size] in haystack:
                return size
    return 0


def _lexical_match_score(haystack: str, terms: list[str]) -> float:
    """Fraction of question concepts found in a candidate, with partial-phrase tolerance."""
    if not terms:
        return 0.0
    low = haystack.casefold()
    numbers = [term for term in terms if term.isdigit() and len(term) >= 3]
    if numbers and not any(re.search(r"(?<![0-9])" + n + r"(?![0-9])", low) for n in numbers):
        return 0.0
    total = 0
    covered = 0
    longest = 0
    for term in terms:
        total += len(term)
        if term in low:
            covered += len(term)
            longest = max(longest, len(term))
            continue
        # A numbered work item often separates the action and its object.
        if (re.fullmatch(r"[一-鿿]{4}", term) and term[:2] in low and term[2:] in low
                and numbers):
            covered += len(term)
            continue
        size = _longest_common_substring(term, low)
        if size:
            covered += size
            longest = max(longest, size)
    if not total or longest < 3:
        return 0.0
    coverage = covered / total
    # Require most of the question's content, otherwise one shared generic phrase
    # (e.g. "处理"/"问题") would surface unrelated notes.
    return coverage if coverage >= 0.6 else 0.0


def _rank_search_results(results: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Rank by lexical relevance + source value, keeping docs from flooding knowledge/history."""
    ranked = sorted(
        results,
        key=lambda item: (
            -item["_rank_score"],
            _KIND_ORDER.get(item["kind"], 9) if not item["kind"].startswith("doc:") else 9,
            item["_order"],
        ),
    )
    if limit <= 0:
        return []
    if len(ranked) <= limit:
        return ranked

    # Reserve room for strong project knowledge / historical evidence when sibling
    # documents merely repeat the same word. Weak matches never displace documents.
    doc_total = sum(1 for item in ranked if item["kind"].startswith("doc:"))
    doc_limit = limit
    if doc_total and limit >= 3:
        best_score = ranked[0]["_rank_score"]
        reserved = []
        for kind in ("memory", "history"):
            best = next((item for item in ranked if item["kind"] == kind), None)
            if best is not None and best["_rank_score"] >= best_score * 0.75:
                reserved.append(kind)
        if reserved:
            doc_limit = max(1, limit - len(reserved))

    selected: list[dict[str, Any]] = []
    skipped_docs: list[dict[str, Any]] = []
    docs_seen = 0
    for item in ranked:
        if len(selected) >= limit:
            break
        if item["kind"].startswith("doc:"):
            if docs_seen >= doc_limit:
                skipped_docs.append(item)
                continue
            docs_seen += 1
        selected.append(item)
    for item in skipped_docs:
        if len(selected) >= limit:
            break
        selected.append(item)
    return selected


_FORMAL_ACTION = re.compile(r"(恢复|重启|部署|迁移|启动|停止|入库|回滚|开启|关闭|启用|禁用|上线|下线)")
_FORMAL_ID = re.compile(r"(?<![a-z0-9_-])[a-z][a-z0-9_]*-\d+(?![a-z0-9_-])")
_FORMAL_CLAUSE = re.compile(r"[。！？；，!?;,\n]+|\.(?=\s|$)")
_FORMAL_MAX_NOTE_BYTES = 8 * 1024 * 1024


def _formal_query(query: str):
    """Use verbatim query words first; split only unambiguous technical actions."""
    literal = query.casefold().strip("。！？!? \t\n")
    terms = literal.split()
    if not terms or len(literal) > 500 or len(terms) > 12:
        return (), (), frozenset()
    ids = frozenset(_FORMAL_ID.findall(literal))
    concepts = []
    for term in _query_lexical_terms(literal):
        parts = [part for part in _FORMAL_ACTION.split(term) if part]
        if len(parts) > 1 and all(len(part) >= 2 for part in parts):
            concepts.extend(parts)
        else:
            concepts.append(term)
    return terms, tuple(dict.fromkeys(concepts)), ids


def _formal_quote_score(quote: str, exact, concepts, ids) -> float:
    """A fact's title or aliases must not lend a subject to another clause."""
    score = 0.0
    for clause in _FORMAL_CLAUSE.split(quote.casefold()):
        if ids and not ids.issubset(_FORMAL_ID.findall(clause)):
            continue
        if all(term in clause for term in exact):
            return 1.0
        if concepts and all(term in clause for term in concepts):
            score = 0.95
    return score


def _safe_existing_vault_file(repo: Path, relative: str) -> Path | None:
    rel = Path(relative)
    if rel.is_absolute() or any(part in {"", ".", ".."} for part in rel.parts):
        return None
    path = repo / rel
    if path.resolve() != path or not path.is_file():
        return None
    return path


def _formal_search_rows(repo: Path, query: str, project: str, limit: int) -> list[dict]:
    """Read the official fact table, and verify current source evidence before recall."""
    import hashlib
    import sqlite3
    from functools import lru_cache

    from amem.knowledge import (
        _evaluation_isolation_enabled,
        _evaluation_rules,
        _matched_evaluation_rule,
        _read_index,
    )

    exact, concepts, ids = _formal_query(query)
    if not exact or limit <= 0:
        return []

    @lru_cache(maxsize=4)
    def source_text(source: str, fingerprint: str) -> str:
        if not source.endswith(".md") or any(p.startswith(".") for p in Path(source).parts):
            return ""
        if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            return ""
        try:
            path = _safe_existing_vault_file(repo, source)
            if path is None:
                return ""
            with path.open("rb") as handle:
                data = handle.read(_FORMAL_MAX_NOTE_BYTES + 1)
            if len(data) > _FORMAL_MAX_NOTE_BYTES or hashlib.sha256(data).hexdigest() != fingerprint:
                return ""
            # Formal read never consults model credentials; require a verbatim
            # quote in the current stored note, not a fresh transformation.
            return data.decode("utf-8")
        except (OSError, ValueError, RuntimeError):
            return ""

    try:
        if _safe_existing_vault_file(repo, ".amem/knowledge.sqlite3") is None:
            return []
        rules = _evaluation_rules(repo) if _evaluation_isolation_enabled() else {}
        found = {1.0: [], 0.95: []}
        seen = set()
        with _read_index(repo) as db:
            # FTS primes ranking; it is not an exclusive filter. Evidence-only
            # matches must remain discoverable even when no FTS term matches.
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            tokens = list(dict.fromkeys(t for t in (*exact, *concepts) if 3 <= len(t) <= 80))[:12]
            official = """SELECT f.path,f.summary,f.evidence,s.fingerprint,s.project
                          FROM fact f JOIN source s USING(path)
                          WHERE s.state='extracted' AND (?='' OR s.project=?)"""
            blocked = set()
            if "manual_batch_disposition" in tables:
                blocked.update(db.execute(
                    "SELECT path,fingerprint FROM manual_batch_disposition WHERE applied_state='review_quarantined'"
                ))
            if "fact_fts" in tables and tokens:
                try:
                    pattern = " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)
                    rows = db.execute(official + " ORDER BY (f.id IN (SELECT rowid FROM fact_fts WHERE fact_fts MATCH ?)) DESC, f.id DESC",
                                      (project, project, pattern))
                except sqlite3.OperationalError:
                    rows = db.execute(official + " ORDER BY f.id DESC", (project, project))
            else:
                rows = db.execute(official + " ORDER BY f.id DESC", (project, project))
            for row in rows:
                source, summary, quote, fingerprint, group = row
                if (not all(isinstance(x, str) for x in row) or not summary.strip()
                        or not quote.strip() or len(quote) > 900):
                    continue
                score = _formal_quote_score(quote, exact, concepts, ids)
                if not score or len(found[score]) >= limit or (source, summary, quote) in seen:
                    continue
                if ((source, fingerprint) in blocked or _matched_evaluation_rule(repo, source, rules)
                        or quote not in source_text(source, fingerprint)):
                    continue
                seen.add((source, summary, quote))
                found[score].append({
                    "source": source, "path": str(repo / source), "entry": one_line_summary(summary, 260),
                    "quote": quote, "project": group, "knowledge_tier": "formal", "score": score,
                })
                if len(found[1.0]) >= limit:
                    break
        return (found[1.0] + found[0.95])[:limit]
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return []


def _evaluation_echo(query, item):
    if re.search(r"amem|自考|评测|召回率|检索效果", query, re.I):
        return False
    text = " ".join(str(item.get(k) or "") for k in ("entry", "summary", "quote", "evidence"))
    return bool(re.search(r"唯一未通过的问题是|自考.{0,24}未过题|amem search.{0,180}(?:未返回|可命中|返回空结果)|retrieval_queries\.json", text, re.I))


_WORK_ITEM = re.compile(r"(?:\bPR|工单|任务号|issue)\s*#?(\d{3,})(?!\d)", re.I)


def _blend_query(query):
    return bool(re.search(r"为什么|为何|怎么|如何|[？?]", query) or _WORK_ITEM.search(query))


def _answer_hits(hits):
    """Avoid treating a restatement of a question as its answer."""
    return [hit for hit in hits if not re.fullmatch(
        r"[^。！？!?\n]{1,160}(?:为什么|为何)[？?。]?", str(hit.get("quote") or "").strip())
        and not re.fullmatch(
        r"(?:用户|提问者)(?:询问|提问|问到|想知道)[^。；]{0,200}(?:是否|怎么|如何|吗|[?？])[^。；]*(?:；[^。]*未见[^。]*证据)?[。]?",
        hit.get("entry", ""))]


def search_memory(
    *,
    query: str = "",
    workspace: str = "",
    scope: str = "all",
    limit: int = 15,
    memory_repo: Path | str | None = None,
    include_formal: bool = True,
    evidence_only_docs: bool | None = None,
    tags=(),
    ranked: bool = False,
    source_day: str = "",
) -> dict[str, Any]:
    from amem.index_service import normalize_source_day, normalize_tags

    wanted_tags = normalize_tags(tags)
    source_day = normalize_source_day(source_day)
    ranked = ranked or bool(source_day)
    norm_scope = str(scope or "all").strip().lower()
    if norm_scope not in {"all", "docs", "memory", "daily", "sessions", "history", "tasks"}:
        raise ValueError("scope 必须是 all、docs、memory、daily、sessions、history 或 tasks")
    repo = resolve_memory_repo(memory_repo)
    raw_query = str(query or "").strip()
    terms = [part.lower() for part in raw_query.split() if part]
    fallback_terms = _query_lexical_terms(raw_query)
    ws_filter = str(workspace or "").strip().lower()
    project = project_slug(str(workspace).strip()) if workspace else ""
    ws_slug = project.lower()
    limit = max(0, int(limit))
    source_limit = max(limit, 12)
    results: list[dict[str, Any]] = []

    blend = norm_scope == "all" and not (source_day or wanted_tags) and _blend_query(raw_query)
    primary = []
    identifiers = _WORK_ITEM.findall(raw_query) if blend else []
    formal_scope = (limit and include_formal and (raw_query or wanted_tags)
                    and norm_scope in {"all", "memory"} and (not ws_filter or project))
    if source_day and norm_scope not in {"all", "memory"}:
        raise ValueError("日期过滤仅适用于 all 或 memory 范围的已核验知识")
    if ranked and formal_scope:
        from amem.index_service import search_ranked_index, search_ranked_local

        filters = dict(project=project, tags=wanted_tags, source_day=source_day, limit=limit)
        ranked_hits = search_ranked_index(repo, raw_query, **filters)
        ranked_hits = [h for h in _answer_hits(ranked_hits) if not _evaluation_echo(raw_query, h)]
        if not ranked_hits:
            ranked_hits = search_ranked_local(repo, raw_query, **filters)
            ranked_hits = [h for h in _answer_hits(ranked_hits) if not _evaluation_echo(raw_query, h)]
        if blend:
            primary = ranked_hits
        elif ranked_hits or source_day:
            return {"scope": norm_scope, "memory_repo": str(repo), "count": len(ranked_hits),
                    "entries": [{"kind": "fact", **item} for item in ranked_hits]}
    if source_day:
        return {"scope": norm_scope, "memory_repo": str(repo), "count": 0, "entries": []}
    if not ranked and formal_scope and raw_query:
        from amem.index_service import search_indexed

        remote = search_indexed(repo, raw_query, project=project, tags=wanted_tags, limit=limit)
        remote = [h for h in _answer_hits(remote) if not _evaluation_echo(raw_query, h)]
        if blend:
            primary = remote
        elif remote:
            return {"scope": norm_scope, "memory_repo": str(repo), "count": len(remote),
                    "entries": [{"kind": "fact", **item} for item in remote]}

    def matches_ws(text_lower: str) -> bool:
        if not ws_filter:
            return True
        return ws_filter in text_lower or (bool(ws_slug) and ws_slug in text_lower)

    def add(kind: str, source: str, entry: str, path: str, score: float,
            extra: dict[str, Any] | None = None) -> None:
        item: dict[str, Any] = {"kind": kind, "source": source, "entry": entry, "path": path}
        if extra:
            item.update(extra)
        if raw_query and _evaluation_echo(raw_query, item):
            return
        if identifiers and not any(re.search(r"(?<![0-9])" + n + r"(?![0-9])",
                                             entry + " " + str(item.get("quote") or "")) for n in identifiers):
            return
        item["_score"] = score
        item["_rank_score"] = score + (_KIND_BOOST.get(kind, 0.0) if raw_query else 0.0)
        if kind != "fact" and len(terms) >= 2 and raw_query.casefold() in entry.casefold():
            item["_rank_score"] += 0.4
        if identifiers and kind == "daily" and any(
                re.search(r"(?:pull_requests/|\bPR\s*#?)" + n + r"\b", entry, re.I) for n in identifiers):
            item["_rank_score"] += 0.55
        if blend and kind == "history" and _lexical_match_score(entry, fallback_terms):
            item["_rank_score"] += 0.12
        item["_order"] = len(results)
        results.append(item)

    def collect(exact: bool) -> None:
        doc_query = raw_query if exact else " ".join(fallback_terms)
        fallback = (not exact) and bool(fallback_terms)
        if norm_scope in {"all", "docs"} and doc_query and (exact or fallback):
            from amem.docs_index import search_docs

            doc_hits = search_docs(
                query=doc_query,
                project=ws_slug or ws_filter,
                limit=source_limit,
                memory_repo=repo,
                evidence_only=(norm_scope == "all" if evidence_only_docs is None else evidence_only_docs),
            )
            for item in doc_hits["entries"]:
                haystack = item["entry"]
                note_path = item.get("note_path")
                if fallback and note_path and Path(note_path).is_file():
                    haystack += "\n" + Path(note_path).read_text(encoding="utf-8", errors="replace")
                score = 1.0 if exact else _lexical_match_score(haystack, fallback_terms)
                if score <= 0:
                    continue
                extra: dict[str, Any] = {"role": item.get("role", "output")}
                if note_path:
                    extra["note_path"] = note_path
                add(f"doc:{item['kind']}", "docs/INDEX.md", item["entry"], item["path"], score, extra)

        if norm_scope in {"all", "memory"} and repo.is_dir():
            curated_files: list[Path] = []
            if (repo / "MEMORY.md").is_file():
                curated_files.append(repo / "MEMORY.md")
            if (repo / "projects").is_dir():
                curated_files.extend(sorted((repo / "projects").rglob("*.md")))
            for md in sorted(repo.glob("*.md")):
                if md.name not in {"MEMORY.md", "AGENTS.md"} and md not in curated_files:
                    curated_files.append(md)
            memory_count = 0
            for md in curated_files:
                if memory_count >= source_limit:
                    break
                rel = md.relative_to(repo).as_posix()
                for line in md.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.strip()
                    if not stripped.startswith("- "):
                        continue
                    lower = (rel + " " + stripped).lower()
                    if not matches_ws(lower):
                        continue
                    if exact:
                        if terms and not all(term in lower for term in terms):
                            continue
                        score = 1.0
                    else:
                        score = _lexical_match_score(rel + "\n" + stripped, fallback_terms)
                        if score <= 0:
                            continue
                    add("memory", rel, stripped, str(md), score)
                    memory_count += 1
                    if memory_count >= source_limit:
                        break

        if norm_scope in {"all", "daily"} and (repo / "daily").is_dir():
            daily_count = 0
            for md in sorted((repo / "daily").glob("*.md"), reverse=True):
                if daily_count >= source_limit:
                    break
                rel = md.relative_to(repo).as_posix()
                for line in md.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.strip()
                    if not stripped.startswith("- "):
                        continue
                    lower = (rel + " " + stripped).lower()
                    if not matches_ws(lower):
                        continue
                    if exact:
                        if terms and not all(term in lower for term in terms):
                            continue
                        score = 1.0
                    else:
                        score = _lexical_match_score(rel + "\n" + stripped, fallback_terms)
                        if score <= 0:
                            continue
                    add("daily", rel, stripped, str(md), score)
                    daily_count += 1
                    if daily_count >= source_limit:
                        break

        if norm_scope in {"all", "sessions"} and (repo / "sessions").is_dir():
            session_count = 0
            session_files = list(sorted((repo / "sessions").glob("*.md"), reverse=True))
            inputs_dir = repo / "sessions" / "inputs"
            if inputs_dir.is_dir():
                input_files = sorted(
                    inputs_dir.glob("*.md"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                session_files.extend(input_files)
            for md in session_files:
                if session_count >= source_limit:
                    break
                rel = md.relative_to(repo).as_posix()
                text = md.read_text(encoding="utf-8", errors="replace")
                lower = (rel + "\n" + text).lower()
                if not matches_ws(lower):
                    continue
                if exact:
                    if terms and not all(term in lower for term in terms):
                        continue
                    score = 1.0
                else:
                    score = _lexical_match_score(lower, fallback_terms)
                    if score <= 0:
                        continue
                if rel.startswith("sessions/inputs/"):
                    matched_lines = [
                        ln.strip() for ln in text.splitlines()
                        if ln.strip() and not ln.startswith("# ") and any(
                            t in ln.lower() for t in (terms or fallback_terms)
                        )
                    ]
                    snippet = " | ".join(matched_lines[:3])[:400] if matched_lines else text[:400]
                    add("session", rel, snippet, str(md), score)
                else:
                    first_h1 = next((ln.lstrip("# ").strip() for ln in text.splitlines() if ln.startswith("# ")), md.stem)
                    add("session", rel, first_h1, str(md), score)
                session_count += 1

        if norm_scope in {"all", "history"} and (repo / "history" / "INDEX.md").is_file():
            hist_idx = repo / "history" / "INDEX.md"
            history_count = 0
            for line in hist_idx.read_text(encoding="utf-8", errors="replace").splitlines():
                if history_count >= source_limit:
                    break
                stripped = line.strip()
                if not stripped.startswith("- "):
                    continue
                lower = stripped.lower()
                if not matches_ws(lower):
                    continue
                match = re.search(r"\[\[(history/[^\]]+)\]\]", stripped)
                note_path = (repo / f"{match.group(1)}.md") if match else None
                body = note_path.read_text(encoding="utf-8", errors="replace") if (note_path and note_path.is_file()) else ""
                haystack = stripped + ("\n" + body if body else "")
                if exact:
                    if terms and not all(term in haystack.lower() for term in terms):
                        continue
                    score = 1.0
                else:
                    score = _lexical_match_score(haystack, fallback_terms)
                    if score <= 0:
                        continue
                if (blend and raw_query in body and not _lexical_match_score(stripped, fallback_terms)
                        and not _answer_hits([{"quote": raw_query}])):
                    # The title concerns a different turn and the match repeats the question.
                    if evidence_only_docs:
                        continue
                    score = min(score, 0.45)
                add(
                    "history",
                    match.group(1) if match else "history/INDEX.md",
                    stripped,
                    str(note_path) if note_path and note_path.is_file() else str(hist_idx),
                    score,
                )
                history_count += 1

        if norm_scope in {"all", "tasks"} and (repo / "tasks" / "INDEX.md").is_file():
            tasks_idx = repo / "tasks" / "INDEX.md"
            lines = [
                ln.strip() for ln in tasks_idx.read_text(encoding="utf-8", errors="replace").splitlines()
                if ln.strip().startswith("- [[")
            ]
            task_count = 0
            for line in reversed(lines):
                if task_count >= source_limit:
                    break
                lower = line.lower()
                if not matches_ws(lower):
                    continue
                end = line.find("]]")
                tid = line[4:end] if end > 4 else ""
                note_path = (repo / "tasks" / f"{tid}.md") if tid else None
                body = note_path.read_text(encoding="utf-8", errors="replace") if (note_path and note_path.is_file()) else ""
                haystack = line + ("\n" + body if body else "")
                if exact:
                    if terms and not all(term in haystack.lower() for term in terms):
                        continue
                    score = 1.0
                else:
                    score = _lexical_match_score(haystack, fallback_terms)
                    if score <= 0:
                        continue
                add(
                    "task",
                    "tasks/INDEX.md",
                    line,
                    str(note_path) if note_path and note_path.is_file() else str(tasks_idx),
                    score,
                    {"task_id": tid},
                )
                task_count += 1

    # Tag filtering belongs to the new formal evidence documents.  Returning
    # untagged Markdown/daily/session rows here would silently bypass the AND
    # filter and could mix an unrelated project conversation into the response.
    if not wanted_tags and limit and (terms or not raw_query):
        collect(exact=True)
    # Only fall back when nothing matched precisely, so normal exact queries keep their behavior.
    if not wanted_tags and limit and (not results or blend) and fallback_terms:
        collect(exact=False)

    if limit and include_formal and (raw_query or wanted_tags) and norm_scope in {"all", "memory"} and (not ws_filter or project):
        from amem.index_service import search_formal

        indexed = primary or search_formal(
            repo, raw_query, project=project, tags=wanted_tags, limit=source_limit, use_index=False,
        )
        # No sealed ES excerpt was accepted. Use local verified evidence, then
        # the legacy SQLite reader if no local evidence document matched.
        if not indexed and not wanted_tags and raw_query:
            indexed = _formal_search_rows(repo, raw_query, project, source_limit)
        for item in indexed:
            fields = dict(item)
            if not _answer_hits([item]):
                # Retain provenance in raw search, never as an answer citation.
                if evidence_only_docs:
                    continue
                fields["score"] = 0.0
                fields["question_only"] = True
            add("fact", fields.pop("source"), fields.pop("entry"), fields.pop("path"),
                min(1.0, fields.pop("score")) if blend else fields.pop("score"), fields)

    if raw_query and results:
        if blend:
            unique = {}
            for row in results:
                key = (row["source"], row["entry"], row.get("quote"))
                if key not in unique or row["_rank_score"] > unique[key]["_rank_score"]:
                    unique[key] = row
            results = list(unique.values())
        selected = _rank_search_results(results, limit)
    else:
        selected = results[:limit]
    entries = [
        {key: value for key, value in item.items() if not key.startswith("_")}
        for item in selected
    ]
    return {
        "scope": norm_scope,
        "memory_repo": str(repo),
        "count": len(entries),
        "entries": entries,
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
