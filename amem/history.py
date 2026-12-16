"""Standalone conversation history archiver for local agents and TB."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import urlparse
from urllib.request import url2pathname

from amem.deliveries import Artifact, collect_artifacts, render_artifacts
from amem.git_stats import collect_git_report, render_git_section
from amem.redact import redact_text
from amem.store import (
    _RepoLock,
    atomic_write_text,
    one_line_summary,
    project_slug,
    record_daily_activity,
    replace_daily_section,
    resolve_memory_repo,
)

ALL_SOURCES = ("antigravity", "codex", "claude", "cursor", "dsh", "openclaw", "tb")

_TEMP_PATH_MARKERS = (
    "/private/tmp",
    "/tmp/",
    "/private/var/folders",
    "/var/folders",
)

_CODEX_BOILERPLATE_PREFIXES = (
    "# AGENTS.md instructions",
    "<INSTRUCTIONS>",
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<user_instructions>",
    "<turn_aborted>",
    "<skill>",
)

_CLAUDE_BOILERPLATE_PREFIXES = (
    "<command-message>",
    "<command-name>",
    "<local-command-",
    "<system-reminder>",
)

_TB_INTERNAL_SESSION_PREFIXES = (
    "TB task rules:",
    "你是 TB 规划器",
    "你是 TB 验收复核员",
    "【流水线目标】",
    "你负责对一个被验收拒收的 TB 流水线步骤做复核",
    "你负责核对一个 TB 流水线步骤是否偏离目标",
    "你是 TB 流水线的监督审校",
)

_DSH_SYSTEM_USER_PREFIXES = (
    "<system-reminder>",
    "Current runtime context.",
    "Time sampled while preparing",
    "[model changed:",
)

_DELIVERABLE_SIGNAL_RE = re.compile(
    r"(飞书|多维表格|表格|仪表盘|视图|落地|已完成|已写入|已创建|已修复|已提交|已合并|已接入|已归档|对账|终审|回归|分支|PR|漏洞|清单|报告|单测|通过|阻塞|P0)"
)
_ARTIFACT_URL_RE = re.compile(
    r"https?://[^\s\)\]>\"']+(?:feishu\.cn|larkoffice\.com|doubao\.com|github\.com|gitee\.com|gitee\.work|gitlab|/pull_requests/|/merge_requests/)[^\s\)\]>\"']*"
)
_NAMED_DELIVERABLE_RE = re.compile(
    r"(?:飞书(?:多维表格|电子表格|云文档|文档|知识库)|多维表格|仪表盘|报告|清单|方案)\s*[「《\"'*]*([^」》\"'\n，。,；;（(]{2,40})[」》\"'*]*"
)
_FILE_ARTIFACT_RE = re.compile(
    r"(?:`|\b)([A-Za-z0-9_./-]+\.(?:md|py|ts|tsx|js|go|java|json|yaml|yml|sql|sh))(?:`|\b)"
)


def _extract_deliverables(rec: ConversationRecord) -> list[str]:
    """Extract concrete URLs, Feishu docs/sheets, PRs, and generated artifact files from assistant turns."""
    urls: list[str] = []
    named: list[str] = []
    seen_norm: set[str] = set()
    for turn in rec.turns:
        if turn.role != "assistant":
            continue
        clean = redact_text(turn.text)
        for url in _ARTIFACT_URL_RE.findall(clean):
            url = url.rstrip(".,;:")
            if url not in urls:
                urls.append(url)
        for m in _NAMED_DELIVERABLE_RE.finditer(clean):
            full = " ".join(m.group(0).split()).strip("*` ")
            norm = full.lower()
            if len(full) >= 4 and norm not in seen_norm:
                seen_norm.add(norm)
                named.append(full)
    items: list[str] = []
    # Keep distinct named deliverables (preferring latest) + key URLs (deduped by path/domain diversity).
    for n in named[-3:]:
        items.append(n)
    # Prefer distinct base URLs (e.g. Feishu base + Gitee PR) rather than 3 views of the same table.
    picked_urls: list[str] = []
    seen_prefixes: set[str] = set()
    for u in reversed(urls):
        prefix = u.split("?", 1)[0]
        if prefix in seen_prefixes:
            continue
        seen_prefixes.add(prefix)
        picked_urls.append(u)
        if len(picked_urls) >= 4:
            break
    for u in reversed(picked_urls):
        items.append(u)
    return items


def _extract_process_details(rec: ConversationRecord) -> list[str]:
    """Build concise sub-bullets capturing the multi-turn conversation arc and concrete deliverables."""
    details: list[str] = []
    user_steps: list[str] = []
    for turn in rec.turns:
        if turn.role != "user":
            continue
        cleaned = _clean_dialogue_text(turn.text)
        if len(cleaned) < 6:
            continue
        short = one_line_summary(redact_text(cleaned), 60)
        if short and (not user_steps or short != user_steps[-1]):
            user_steps.append(short)
        if len(user_steps) >= 4:
            break
    if len(user_steps) >= 2:
        details.append("过程：" + " → ".join(user_steps))

    deliverables = _extract_deliverables(rec)
    if deliverables:
        details.append("产物：" + "；".join(deliverables))
    return details

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_WRAPPER_BLOCK_RE = re.compile(
    r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|environment_context|IDE_STATE|system-reminder|user_instructions|permissions instructions)\b[^>]*>.*?</\1>",
    re.DOTALL,
)


@dataclass
class ConversationTurn:
    role: str  # "user" | "assistant"
    text: str
    timestamp: str = ""


@dataclass
class ConversationRecord:
    agent: str
    conv_id: str
    title: str
    day: str  # YYYY-MM-DD (local time)
    updated_at: str  # ISO string (local time)
    workspace: str = ""
    turns: list[ConversationTurn] = field(default_factory=list)
    preview: str = ""
    task_id: str = ""

    @property
    def short_id(self) -> str:
        clean = re.sub(r"[^0-9A-Za-z_-]+", "", self.conv_id)
        if self.agent in {"cursor", "openclaw"}:
            return (clean or "unknown").lower()
        if clean.startswith("session-"):
            clean = clean[len("session-"):]
        return (clean[:8] or "unknown").lower()


def _is_temp_workspace(path_str: str) -> bool:
    if not path_str:
        return False
    norm = path_str.replace("\\", "/")
    if norm in {"/tmp", "/private/tmp"}:
        return True
    return any(marker in norm for marker in _TEMP_PATH_MARKERS)


def _clean_dialogue_text(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    match = _USER_REQUEST_RE.search(raw)
    if match:
        raw = match.group(1).strip()
    raw = _WRAPPER_BLOCK_RE.sub("", raw).strip()
    raw = re.sub(r"</?USER_REQUEST>", "", raw).strip()
    return raw


def _is_tb_internal_session(turns: list[ConversationTurn], title: str = "") -> bool:
    first_user = next((t.text.lstrip() for t in turns if t.role == "user" and t.text.strip()), "")
    for candidate in (first_user, title.lstrip()):
        if any(candidate.startswith(prefix) for prefix in _TB_INTERNAL_SESSION_PREFIXES):
            return True
    return False


def _to_local_dt(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val > 1e12:
            val /= 1000.0
        if val <= 0:
            return None
        try:
            return datetime.fromtimestamp(val, tz=timezone.utc).astimezone()
        except (OSError, OverflowError, ValueError):
            return None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return _to_local_dt(int(text))
    cleaned = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        try:
            dt = datetime.fromisoformat(cleaned.replace(" ", "T"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone()


def _uri_to_path(uri: str) -> str:
    text = str(uri or "").strip()
    if text.startswith("file://"):
        return url2pathname(urlparse(text).path)
    return text


def _extract_text_blocks(content: Any, *, allow_types: tuple[str, ...]) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            if block.strip():
                parts.append(block.strip())
            continue
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "")
        if allow_types and btype not in allow_types:
            continue
        text = block.get("text")
        if isinstance(text, str) and text.strip():
            parts.append(text.strip())
    return "\n\n".join(parts).strip()


def _clip_turn(text: str) -> str:
    return redact_text(text.strip())


@contextmanager
def _open_sqlite_snapshot(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Copy a SQLite DB along with -wal/-shm into a temp dir so live WAL writes are visible."""
    with tempfile.TemporaryDirectory(prefix="amem-sqlite-") as tmp:
        tmp_dir = Path(tmp)
        copied = tmp_dir / db_path.name
        shutil.copy2(db_path, copied)
        for suffix in ("-wal", "-shm"):
            side = Path(str(db_path) + suffix)
            if side.is_file():
                try:
                    shutil.copy2(side, tmp_dir / side.name)
                except OSError:
                    pass
        conn = sqlite3.connect(str(copied))
        try:
            yield conn
        finally:
            conn.close()


def _extract_outcome_clause(assistant_text: str, limit: int = 110) -> str:
    lines = [ln.strip() for ln in assistant_text.splitlines() if ln.strip()]
    best = ""
    fallback = ""
    for line in lines:
        if line.startswith(("```", "---", "|", ">", "![")):
            continue
        cleaned = re.sub(r"^#+\s*", "", line)
        cleaned = re.sub(r"^[-*•]\s*", "", cleaned)
        cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
        cleaned = re.sub(r"\*\*([^*]+)\*\*", r"\1", cleaned)
        cleaned = " ".join(cleaned.split()).strip()
        if len(cleaned) < 8:
            continue
        if not fallback:
            fallback = cleaned
        if _DELIVERABLE_SIGNAL_RE.search(cleaned):
            best = cleaned
            break
    chosen = best or fallback
    if len(chosen) > limit:
        return chosen[: limit - 1].rstrip() + "…"
    return chosen


def _daily_conversation_summary(rec: ConversationRecord, max_chars: int = 380) -> str:
    """Build a multi-turn daily summary capturing key deliverables across the entire session."""
    clean_title = one_line_summary(redact_text(_clean_dialogue_text(rec.title)), 90)
    clauses: list[str] = []
    seen_norm: set[str] = set()

    def add_clause(text: str) -> None:
        item = one_line_summary(redact_text(text), 115)
        if not item or len(item) < 4:
            return
        norm = re.sub(r"\s+", "", item.lower())[:28]
        if norm in seen_norm:
            return
        seen_norm.add(norm)
        clauses.append(item)

    if clean_title and not re.fullmatch(r"tb-\d{8}-\d{6}-\w+", clean_title):
        add_clause(clean_title)

    outcomes: list[str] = []
    for idx, turn in enumerate(rec.turns):
        if turn.role != "assistant":
            continue
        if len(turn.text) < 40 and not _DELIVERABLE_SIGNAL_RE.search(turn.text):
            continue
        clause = _extract_outcome_clause(turn.text, limit=110)
        if clause and _DELIVERABLE_SIGNAL_RE.search(clause):
            outcomes.append(clause)
        elif not outcomes and idx == len(rec.turns) - 1 and clause:
            outcomes.append(clause)

    # Prefer the LAST (most recent/final) outcomes so superseded intermediate states never crowd out final results.
    selected_outcomes = outcomes[-3:] if len(outcomes) > 3 else outcomes
    for item in selected_outcomes:
        if len(clauses) >= 4:
            break
        add_clause(item)

    if len(clauses) < 2:
        for turn in rec.turns:
            if turn.role != "user":
                continue
            cleaned = _clean_dialogue_text(turn.text)
            if len(cleaned) < 8:
                continue
            add_clause(cleaned)
            if len(clauses) >= 3:
                break

    if not clauses and rec.preview:
        add_clause(_clean_dialogue_text(rec.preview))

    joined = "；".join(clauses)
    if len(joined) > max_chars:
        return joined[: max_chars - 1].rstrip() + "…"
    return joined or clean_title or rec.short_id


# ---------------------------------------------------------------------------
# 1. Antigravity
# ---------------------------------------------------------------------------

def _read_agy_transcript(brain_dir: Path, conv_id: str) -> list[ConversationTurn]:
    path = brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not path.is_file():
        return []
    turns: list[ConversationTurn] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        src = str(obj.get("source") or "")
        typ = str(obj.get("type") or "")
        content = str(obj.get("content") or "").strip()
        if not content:
            continue
        dt = _to_local_dt(obj.get("created_at"))
        ts = dt.isoformat() if dt else ""
        if src == "USER_EXPLICIT" and typ == "USER_INPUT":
            cleaned = _clean_dialogue_text(content)
            if cleaned:
                turns.append(ConversationTurn("user", cleaned, ts))
        elif src == "MODEL" and typ == "PLANNER_RESPONSE":
            turns.append(ConversationTurn("assistant", content, ts))
    return turns


def collect_antigravity(home: Path, *, task_sessions: dict[str, str] | None = None) -> list[ConversationRecord]:
    db_path = home / ".gemini" / "antigravity" / "conversation_summaries.db"
    brain_dir = home / ".gemini" / "antigravity" / "brain"
    if not db_path.is_file():
        return []

    records: list[ConversationRecord] = []
    try:
        with _open_sqlite_snapshot(db_path) as conn:
            fts_bodies: dict[str, tuple[list[str], list[str]]] = {}
            try:
                for cid, u_body, a_body in conn.execute(
                    "SELECT conversation_id, user_body, agent_body FROM conversations_fts ORDER BY chunk_index ASC"
                ):
                    bucket = fts_bodies.setdefault(str(cid), ([], []))
                    if isinstance(u_body, str) and u_body.strip():
                        bucket[0].append(_clean_dialogue_text(u_body))
                    if isinstance(a_body, str) and a_body.strip():
                        bucket[1].append(a_body.strip())
            except sqlite3.Error:
                pass

            rows = conn.execute(
                "SELECT conversation_id, title, preview, last_modified_time, workspace_uris, nesting_depth "
                "FROM conversation_summaries ORDER BY last_modified_time DESC"
            ).fetchall()
            for cid, title, preview, mtime, ws_raw, depth in rows:
                conv_id = str(cid or "").strip()
                task_id = (task_sessions or {}).get(conv_id.removeprefix("session-"), "")
                if int(depth or 0) > 0 and not task_id:
                    continue
                if not conv_id:
                    continue
                workspace = ""
                try:
                    uris = json.loads(ws_raw) if isinstance(ws_raw, str) and ws_raw.strip() else []
                    if isinstance(uris, list) and uris:
                        workspace = _uri_to_path(str(uris[0]))
                except json.JSONDecodeError:
                    workspace = _uri_to_path(str(ws_raw or ""))
                if _is_temp_workspace(workspace) and not task_id:
                    continue

                dt = _to_local_dt(mtime) or datetime.now().astimezone()
                turns = _read_agy_transcript(brain_dir, conv_id)
                if not turns and conv_id in fts_bodies:
                    u_parts, a_parts = fts_bodies[conv_id]
                    if u_parts:
                        turns.append(ConversationTurn("user", "\n\n".join(p for p in u_parts if p)))
                    if a_parts:
                        turns.append(ConversationTurn("assistant", "\n\n".join(a_parts)))
                clean_title = _clean_dialogue_text(str(title or ""))
                clean_preview = _clean_dialogue_text(str(preview or ""))
                if _is_tb_internal_session(turns, clean_title or clean_preview) and not task_id:
                    continue
                if not clean_title:
                    first_user = next((t.text for t in turns if t.role == "user"), "")
                    clean_title = one_line_summary(first_user or clean_preview or conv_id[:8], 80)
                if not turns and not clean_preview:
                    continue
                records.append(ConversationRecord(
                    agent="antigravity",
                    task_id=task_id,
                    conv_id=conv_id,
                    title=clean_title,
                    day=dt.strftime("%Y-%m-%d"),
                    updated_at=dt.isoformat(timespec="seconds"),
                    workspace=workspace,
                    turns=turns,
                    preview=clean_preview,
                ))
    except (sqlite3.Error, OSError):
        return []
    return records


# ---------------------------------------------------------------------------
# 2. Codex (JSONL sessions + codex.db local_thread_catalog fallback)
# ---------------------------------------------------------------------------

def _is_codex_boilerplate(text: str) -> bool:
    stripped = text.lstrip()
    return any(stripped.startswith(prefix) for prefix in _CODEX_BOILERPLATE_PREFIXES)


def collect_codex(home: Path) -> list[ConversationRecord]:
    by_id: dict[str, ConversationRecord] = {}
    roots = [home / ".codex" / "sessions", home / ".codex" / "archived_sessions"]
    files: list[Path] = []
    for root in roots:
        if root.is_dir():
            files.extend(sorted(root.rglob("*.jsonl")))
    for path in files:
        conv_id = path.stem
        workspace = ""
        last_dt: datetime | None = None
        turns: list[ConversationTurn] = []
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            dt = _to_local_dt(obj.get("timestamp"))
            if dt is not None:
                last_dt = dt
            etype = obj.get("type")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if etype == "session_meta":
                if payload.get("id"):
                    conv_id = str(payload["id"])
                if payload.get("cwd"):
                    workspace = str(payload["cwd"])
                meta_dt = _to_local_dt(payload.get("timestamp"))
                if meta_dt is not None and last_dt is None:
                    last_dt = meta_dt
            elif etype == "response_item" and payload.get("type") == "message":
                role = str(payload.get("role") or "")
                if role not in {"user", "assistant"}:
                    continue
                allow = ("input_text", "text") if role == "user" else ("output_text", "text")
                text = _extract_text_blocks(payload.get("content"), allow_types=allow)
                if not text:
                    continue
                if role == "user" and _is_codex_boilerplate(text):
                    continue
                ts = dt.isoformat() if dt else ""
                turns.append(ConversationTurn(role, text, ts))
        if _is_temp_workspace(workspace) or not turns or _is_tb_internal_session(turns):
            continue
        if last_dt is None:
            last_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).astimezone()
        first_user = next((t.text for t in turns if t.role == "user"), turns[0].text)
        prior = by_id.get(conv_id)
        if prior is not None:
            previous = Counter((turn.role, turn.timestamp, turn.text) for turn in prior.turns)
            repeats: Counter = Counter()
            older = list(prior.turns)
            for turn in turns:
                key = turn.role, turn.timestamp, turn.text
                repeats[key] += 1
                if repeats[key] > previous[key]:
                    older.append(turn)
            turns = sorted(older, key=lambda turn: turn.timestamp)
            last_dt = max(last_dt, _to_local_dt(prior.updated_at) or last_dt)
        by_id[conv_id] = ConversationRecord(
            agent="codex",
            conv_id=conv_id,
            title=one_line_summary(first_user, 80),
            day=last_dt.strftime("%Y-%m-%d"),
            updated_at=last_dt.isoformat(timespec="seconds"),
            workspace=workspace,
            turns=turns,
        )

    # Supplement with ~/.codex/sqlite/codex.db local_thread_catalog for threads without local JSONL.
    codex_db = home / ".codex" / "sqlite" / "codex.db"
    if codex_db.is_file():
        try:
            with _open_sqlite_snapshot(codex_db) as conn:
                rows = conn.execute(
                    "SELECT thread_id, display_title, source_updated_at, cwd "
                    "FROM local_thread_catalog ORDER BY source_updated_at DESC"
                ).fetchall()
                for tid, title, updated_at, cwd in rows:
                    thread_id = str(tid or "").strip()
                    if not thread_id or thread_id in by_id:
                        continue
                    ws = str(cwd or "").strip()
                    if _is_temp_workspace(ws):
                        continue
                    clean_title = _clean_dialogue_text(str(title or ""))
                    if not clean_title or _is_tb_internal_session([], clean_title):
                        continue
                    dt = _to_local_dt(updated_at)
                    if dt is None:
                        continue
                    by_id[thread_id] = ConversationRecord(
                        agent="codex",
                        conv_id=thread_id,
                        title=one_line_summary(clean_title, 80),
                        day=dt.strftime("%Y-%m-%d"),
                        updated_at=dt.isoformat(timespec="seconds"),
                        workspace=ws,
                        preview=clean_title,
                    )
        except (sqlite3.Error, OSError):
            pass

    return list(by_id.values())


# ---------------------------------------------------------------------------
# 3. Claude Code
# ---------------------------------------------------------------------------

def _is_claude_boilerplate(text: str) -> bool:
    stripped = text.lstrip()
    return any(stripped.startswith(prefix) for prefix in _CLAUDE_BOILERPLATE_PREFIXES)


def collect_claude(home: Path, *, task_sessions: dict[str, str] | None = None) -> list[ConversationRecord]:
    records_by_id: dict[str, ConversationRecord] = {}
    projects_dir = home / ".claude" / "projects"
    if projects_dir.is_dir():
        for path in sorted(projects_dir.rglob("*.jsonl")):
            conv_id = path.stem
            workspace = ""
            last_dt: datetime | None = None
            turns: list[ConversationTurn] = []
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("sessionId"):
                    conv_id = str(obj["sessionId"])
                if obj.get("cwd") and not workspace:
                    workspace = str(obj["cwd"])
                dt = _to_local_dt(obj.get("timestamp"))
                if dt is not None:
                    last_dt = dt
                etype = obj.get("type")
                if etype not in {"user", "assistant"}:
                    continue
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                text = _extract_text_blocks(msg.get("content"), allow_types=("text",))
                if not text:
                    continue
                if etype == "user" and _is_claude_boilerplate(text):
                    continue
                ts = dt.isoformat() if dt else ""
                turns.append(ConversationTurn(str(etype), text, ts))
            task_id = (task_sessions or {}).get(conv_id.removeprefix("session-"), "")
            if not turns or (not task_id and (_is_temp_workspace(workspace) or _is_tb_internal_session(turns))):
                continue
            if last_dt is None:
                last_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).astimezone()
            first_user = next((t.text for t in turns if t.role == "user"), turns[0].text)
            records_by_id[conv_id] = ConversationRecord(
                agent="claude",
                task_id=task_id,
                conv_id=conv_id,
                title=one_line_summary(first_user, 80),
                day=last_dt.strftime("%Y-%m-%d"),
                updated_at=last_dt.isoformat(timespec="seconds"),
                workspace=workspace,
                turns=turns,
            )

    history_path = home / ".claude" / "history.jsonl"
    if history_path.is_file():
        grouped: dict[str, dict[str, Any]] = {}
        try:
            lines = history_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for line in lines:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            sid = str(obj.get("sessionId") or "").strip()
            if not sid or sid in records_by_id:
                continue
            proj = str(obj.get("project") or "").strip()
            if _is_temp_workspace(proj):
                continue
            display = str(obj.get("display") or "").strip()
            if not display or _is_claude_boilerplate(display):
                continue
            dt = _to_local_dt(obj.get("timestamp"))
            bucket = grouped.setdefault(sid, {"workspace": proj, "dt": dt, "turns": []})
            if proj and not bucket["workspace"]:
                bucket["workspace"] = proj
            if dt is not None and (bucket["dt"] is None or dt > bucket["dt"]):
                bucket["dt"] = dt
            ts = dt.isoformat() if dt else ""
            bucket["turns"].append(ConversationTurn("user", display, ts))
        for sid, info in grouped.items():
            dt = info["dt"] or datetime.now().astimezone()
            turns = info["turns"]
            if not turns or _is_tb_internal_session(turns):
                continue
            records_by_id[sid] = ConversationRecord(
                agent="claude",
                conv_id=sid,
                title=one_line_summary(turns[0].text, 80),
                day=dt.strftime("%Y-%m-%d"),
                updated_at=dt.isoformat(timespec="seconds"),
                workspace=info["workspace"],
                turns=turns,
            )
    return list(records_by_id.values())


# ---------------------------------------------------------------------------
# Cursor Desktop
# ---------------------------------------------------------------------------

def _cursor_json(raw: str | bytes) -> Any:
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def collect_cursor(home: Path) -> list[ConversationRecord]:
    user_dir = home / "Library" / "Application Support" / "Cursor" / "User"
    if os.name == "nt":
        user_dir = home / "AppData" / "Roaming" / "Cursor" / "User"
    db_path = user_dir / "globalStorage" / "state.vscdb"
    metadata: dict[str, dict] = {}
    headers: dict[str, list] = {}
    bubbles: dict[str, dict[str, ConversationTurn]] = {}
    if db_path.is_file():
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
        try:
            conn.execute("BEGIN")
            for key, raw in conn.execute(
                "SELECT key, value FROM cursorDiskKV "
                "WHERE key GLOB 'composerData:*' OR key GLOB 'composerConvHeaders:*'"
            ):
                kind, cid = key.split(":", 1)
                obj = _cursor_json(raw)
                if kind == "composerData" and isinstance(obj, dict):
                    metadata[cid] = obj
                if kind == "composerConvHeaders" and isinstance(obj, list):
                    headers[cid] = obj
            for key, kind, text, stamp in conn.execute(
                "SELECT key, json_extract(value, '$.type'), json_extract(value, '$.text'), "
                "json_extract(value, '$.createdAt') FROM cursorDiskKV "
                "WHERE key GLOB 'bubbleId:*' AND json_valid(value)"
            ):
                if kind not in (1, 2) or not isinstance(text, str) or not text.strip():
                    continue
                cid, _, bid = key.removeprefix("bubbleId:").partition(":")
                if not bid:
                    continue
                dt = _to_local_dt(stamp)
                bubbles.setdefault(cid, {})[bid] = ConversationTurn(
                    "user" if kind == 1 else "assistant", text.strip(), dt.isoformat() if dt else ""
                )
        except sqlite3.OperationalError as exc:
            if "no such table: cursorDiskKV" not in str(exc):
                raise
        finally:
            conn.close()

    transcripts = {
        p.stem: p for p in sorted((home / ".cursor" / "projects").glob("*/agent-transcripts/*/*.jsonl"))
        if p.parent.name == p.stem
    }
    records: list[ConversationRecord] = []
    for cid in sorted(bubbles.keys() | transcripts.keys()):
        info = metadata.get(cid, {})
        workspace = ""
        identifier = info.get("workspaceIdentifier")
        if isinstance(identifier, dict):
            uri = identifier.get("uri")
            if isinstance(uri, dict):
                workspace = _uri_to_path(str(uri.get("fsPath") or uri.get("external") or ""))
            wid = identifier.get("id")
            if not workspace and isinstance(wid, str) and re.fullmatch(r"[0-9a-f]+", wid):
                try:
                    local_ws = _cursor_json((user_dir / "workspaceStorage" / wid / "workspace.json").read_text())
                except OSError:
                    local_ws = None
                if isinstance(local_ws, dict):
                    workspace = _uri_to_path(str(local_ws.get("folder") or local_ws.get("workspace") or ""))
        if _is_temp_workspace(workspace):
            continue

        turns: list[ConversationTurn] = []
        available = bubbles.get(cid, {})
        order = headers.get(cid) or info.get("fullConversationHeadersOnly") or []
        if order:
            for item in order:
                if not isinstance(item, dict):
                    continue
                bid = item.get("bubbleId")
                turn = available.get(bid) if isinstance(bid, str) else None
                if turn:
                    dt = _to_local_dt(item.get("createdAt"))
                    turns.append(ConversationTurn(turn.role, turn.text, dt.isoformat() if dt else turn.timestamp))
        else:
            turns = sorted(available.values(), key=lambda turn: turn.timestamp)
        last_dt = _to_local_dt(info.get("lastUpdatedAt")) or _to_local_dt(info.get("createdAt"))
        transcript = transcripts.get(cid)
        if not turns and transcript:
            try:
                with transcript.open(encoding="utf-8", errors="replace") as stream:
                    for line in stream:
                        obj = _cursor_json(line)
                        if not isinstance(obj, dict) or obj.get("role") not in ("user", "assistant"):
                            continue
                        message = obj.get("message")
                        if isinstance(message, dict):
                            body = _extract_text_blocks(message.get("content"), allow_types=("text",))
                            if body:
                                turns.append(ConversationTurn(obj["role"], body))
                last_dt = last_dt or _to_local_dt(transcript.stat().st_mtime)
            except OSError:
                continue
        if not turns:
            continue
        last_turn = max((turn.timestamp for turn in turns), default="")
        turn_dt = _to_local_dt(last_turn)
        last_dt = max(filter(None, (last_dt, turn_dt)), default=None)
        if last_dt is None:
            continue
        first_user = next((turn.text for turn in turns if turn.role == "user"), turns[0].text)
        title = str(info.get("name") or "").strip() or one_line_summary(first_user, 80)
        records.append(ConversationRecord(
            agent="cursor", conv_id=cid, title=title, day=last_dt.strftime("%Y-%m-%d"),
            updated_at=last_dt.isoformat(timespec="seconds"), workspace=workspace, turns=turns,
        ))
    return records


# ---------------------------------------------------------------------------
# 4. DSH Desktop / Headless Sessions
# ---------------------------------------------------------------------------

def collect_dsh(home: Path, *, task_sessions: dict[str, str] | None = None) -> list[ConversationRecord]:
    sessions_root = home / ".dsh" / "sessions"
    if not sessions_root.is_dir():
        return []
    try:
        import zstandard
    except ImportError:
        return []

    bindings = task_sessions or {}
    dctx = zstandard.ZstdDecompressor()
    records: list[ConversationRecord] = []

    for ws_dir in sorted(sessions_root.iterdir()):
        if not ws_dir.is_dir():
            continue
        temp_dir = any(bad in ws_dir.name for bad in ("private-var-folders", "private-tmp", "-tmp-"))
        for zfile in sorted(ws_dir.glob("session-*/session.v4.jsonl.zstd")):
            path_task_id = bindings.get(zfile.parent.name.removeprefix("session-"), "")
            if temp_dir and not path_task_id:
                continue
            try:
                with zfile.open("rb") as fh:
                    raw = dctx.stream_reader(fh).read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                continue
            conv_id = zfile.parent.name
            workspace = ""
            title = ""
            depth = 0
            last_dt: datetime | None = None
            turns: list[ConversationTurn] = []
            for line in raw.splitlines():
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                etype = obj.get("type")
                dt = _to_local_dt(obj.get("time") or obj.get("createdAt"))
                if dt is not None:
                    last_dt = dt
                if etype == "session":
                    if obj.get("id"):
                        conv_id = str(obj["id"])
                    if obj.get("cwd"):
                        workspace = str(obj["cwd"])
                    depth = int(obj.get("delegationDepth") or 0)
                elif etype == "session/title":
                    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
                    if data.get("title"):
                        title = str(data["title"]).strip()
                elif etype == "user/message":
                    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
                    text = _extract_text_blocks(data.get("content"), allow_types=("text",))
                    if text and not any(text.lstrip().startswith(p) for p in _DSH_SYSTEM_USER_PREFIXES):
                        ts = dt.isoformat() if dt else ""
                        turns.append(ConversationTurn("user", text, ts))
                elif etype == "assistant/message":
                    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
                    msg = data.get("message") if isinstance(data.get("message"), dict) else {}
                    text = _extract_text_blocks(msg.get("content"), allow_types=("text",))
                    if text:
                        ts = dt.isoformat() if dt else ""
                        turns.append(ConversationTurn("assistant", text, ts))
            task_id = bindings.get(conv_id.removeprefix("session-"), path_task_id)
            if not turns or (not task_id and (depth > 0 or _is_temp_workspace(workspace))):
                continue
            if _is_tb_internal_session(turns, title) and not task_id:
                continue
            if last_dt is None:
                last_dt = datetime.fromtimestamp(zfile.stat().st_mtime, tz=timezone.utc).astimezone()
            if not title:
                first_user = next((t.text for t in turns if t.role == "user"), turns[0].text)
                title = one_line_summary(first_user, 80)
            records.append(ConversationRecord(
                agent="dsh",
                task_id=task_id,
                conv_id=conv_id,
                title=title,
                day=last_dt.strftime("%Y-%m-%d"),
                updated_at=last_dt.isoformat(timespec="seconds"),
                workspace=workspace,
                turns=turns,
            ))
    return records


# ---------------------------------------------------------------------------
# 5. TB Task Records (read directly from ~/.tb/tasks without importing tb)
# ---------------------------------------------------------------------------

def _sync_tb_tasks(
    tb_data_dir: Path,
    repo: Path,
    *,
    since: str | None,
    pending_sources: list[tuple[Path, str, str]],
) -> tuple[int, dict[str, str], set[str], dict[str, set[str]]]:
    count = 0
    tb_sessions: dict[str, str] = {}
    days: set[str] = set()
    workspaces_by_day: dict[str, set[str]] = {}
    tasks_root = tb_data_dir / "tasks"
    if not tasks_root.is_dir():
        return 0, tb_sessions, days, workspaces_by_day

    for status_dir in ("done", "failed", "canceled", "running", "pending", "needs_input", "input_blocked"):
        folder = tasks_root / status_dir
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.json")):
            try:
                task = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(task, dict):
                continue
            execution = task.get("execution") if isinstance(task.get("execution"), dict) else {}
            task_id = str(task.get("id") or path.stem)
            if execution.get("session_id"):
                tb_sessions[str(execution["session_id"]).removeprefix("session-")] = task_id
            if status_dir not in {"done", "failed", "canceled"}:
                continue
            ws = str(task.get("workspace") or "")
            if _is_temp_workspace(ws):
                continue
            dt = _to_local_dt(task.get("finished_at") or task.get("updated_at") or task.get("created_at"))
            day = dt.strftime("%Y-%m-%d") if dt else datetime.now().astimezone().strftime("%Y-%m-%d")
            hm = dt.strftime("%H:%M") if dt else None
            if since and day < since:
                continue
            note_path = repo / "tasks" / f"{task_id}.md"
            if not note_path.is_file():
                # Backfill a clean Obsidian note for older TB tasks.
                proj = project_slug(ws)
                title = redact_text(str(task.get("title") or task_id).strip())
                lines = [
                    "---",
                    f"id: {json.dumps(task_id, ensure_ascii=False)}",
                    f"title: {json.dumps(title, ensure_ascii=False)}",
                    f"status: {json.dumps(status_dir, ensure_ascii=False)}",
                    f"tier: {json.dumps(str(task.get('tier') or 'mid'), ensure_ascii=False)}",
                    "---",
                    "",
                    f"# {title}",
                    "",
                    f"> 关联：[[INDEX]] · [[daily/{day}]]" + (f" · 项目 [[projects/{proj}]]" if proj else ""),
                    "",
                ]
                if task.get("prompt"):
                    lines.extend(["## Prompt", "", redact_text(str(task["prompt"]).strip()), ""])
                if task.get("result"):
                    lines.extend(["## Result", "", redact_text(str(task["result"]).strip()), ""])
                if task.get("error"):
                    lines.extend(["## Error", "", redact_text(str(task["error"]).strip()), ""])
                atomic_write_text(note_path, "\n".join(lines))

            pending_sources.append((note_path, project_slug(ws), day))
            record_daily_activity(
                f"task:{task_id}",
                str(task.get("title") or task_id),
                agent=f"tb/{task.get('tier') or 'mid'}",
                workspace=ws or None,
                link=f"[[tasks/{task_id}]]",
                status=status_dir,
                date=day,
                at_time=hm,
                section="## TB 子任务记录",
                memory_repo=repo,
            )
            count += 1
            days.add(day)
            if ws:
                workspaces_by_day.setdefault(day, set()).add(ws)
    return count, tb_sessions, days, workspaces_by_day


# ---------------------------------------------------------------------------
# Rendering & Sync Engine
# ---------------------------------------------------------------------------

def _render_conversation_note(rec: ConversationRecord) -> str:
    proj = project_slug(rec.workspace)
    clean_title = redact_text(_clean_dialogue_text(rec.title)).strip() or rec.short_id
    tags = ["history", f"agent/{rec.agent}"]
    if proj:
        tags.append(f"project/{proj}")

    meta_lines = [
        "---",
        f"id: {json.dumps(rec.conv_id, ensure_ascii=False)}",
        f"title: {json.dumps(clean_title, ensure_ascii=False)}",
        "aliases:",
        f"  - {json.dumps(clean_title, ensure_ascii=False)}",
        f"agent: {json.dumps(rec.agent, ensure_ascii=False)}",
        f"date: {json.dumps(rec.day, ensure_ascii=False)}",
        f"updated_at: {json.dumps(rec.updated_at, ensure_ascii=False)}",
        f"turns: {len(rec.turns)}",
        "tags:",
        *[f"  - {t}" for t in tags],
    ]
    if proj:
        meta_lines.append(f"project: {json.dumps(proj, ensure_ascii=False)}")
    if rec.workspace:
        meta_lines.append(f"workspace: {json.dumps(rec.workspace, ensure_ascii=False)}")
    meta_lines.append("---")

    links = ["[[history/INDEX]]", f"[[daily/{rec.day}]]"]
    if proj:
        links.append(f"项目 [[projects/{proj}]]")
    if rec.task_id:
        links.append(f"TB [[tasks/{rec.task_id}]]")
    link_bar = "> 关联：" + " · ".join(links)

    sections = ["\n".join(meta_lines), f"# {clean_title}", link_bar]
    if rec.preview and not rec.turns:
        sections.append("## 摘要\n\n" + _clip_turn(rec.preview))
    elif rec.turns:
        dialogue: list[str] = ["## 对话记录"]
        shown = rec.turns
        for idx, turn in enumerate(shown, start=1):
            speaker = "👤 User" if turn.role == "user" else f"🤖 {rec.agent}"
            stamp = f" `{turn.timestamp}`" if turn.timestamp else ""
            body = _clip_turn(turn.text)
            # A pasted Markdown heading must not escape this conversation's
            # transcript section and become a top-level note heading.
            body = re.sub(r"(?m)^(#{1,6})(?=\s)", r"#\1", body)
            dialogue.append(f"### {speaker}{stamp}\n\n{body}")
        sections.append("\n\n".join(dialogue))

    return "\n\n".join(sections) + "\n"


_DAILY_TIMELINE_HEADING = "## 会话正文时间线"
_DAILY_ARCHIVE_LEGACY_HEADING = "## 旧版内嵌正文"
_DAILY_BLOCK_START_RE = re.compile(r"(?m)^### \d{2}:\d{2} · ")
_DAILY_LEGACY_PREAMBLE = "按北京时间排列。已清洗系统包装并脱敏。"


def _render_timeline_block(
    moment: datetime,
    actor: str,
    role: str,
    source: str,
    body: str,
    *,
    precision: str = "",
) -> tuple[str, str]:
    """Render one timestamped conversation block (heading + source link + quoted body)."""
    fence = "`" * max(3, 1 + max((len(match[0]) for match in re.finditer(r"`+", body)), default=0))
    quoted = "\n".join("> " + line for line in body.splitlines())
    block = (
        f"### {moment:%H:%M} · {actor} · {role}{precision}\n\n"
        f"[[{source}|会话出处]]\n\n"
        f"> {fence}text\n{quoted}\n> {fence}"
    )
    return moment.isoformat(), block


def _block_signature(block: str) -> str:
    return "\n".join(line.rstrip() for line in block.strip().splitlines())


def _split_timeline_blocks(body: str, day: str) -> tuple[list[tuple[str, str]], str]:
    """Split a timeline body into (sort_key, block) pairs; return any unparseable prefix as legacy text."""
    cleaned = body.strip()
    if not cleaned:
        return [], ""
    starts = list(_DAILY_BLOCK_START_RE.finditer(cleaned))
    if not starts:
        return [], cleaned
    prefix = cleaned[: starts[0].start()].strip()
    if prefix:
        return [], cleaned
    blocks: list[tuple[str, str]] = []
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(cleaned)
        text = cleaned[match.start():end].strip()
        if not text:
            continue
        clock = match.group()[4:9]
        blocks.append((f"{day}T{clock}:00", text))
    return blocks, ""


def _parse_legacy_inline(text: str, day: str) -> tuple[list[tuple[str, str]], str]:
    """Parse old inline daily timeline text into blocks; keep unstructured text verbatim."""
    body = text.strip()
    if not body:
        return [], ""
    if body.startswith(_DAILY_LEGACY_PREAMBLE):
        body = body[len(_DAILY_LEGACY_PREAMBLE):].strip()
    return _split_timeline_blocks(body, day)


def _read_daily_archive(path: Path, day: str) -> tuple[list[tuple[str, str]], str]:
    if not path.is_file():
        return [], ""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    timeline_idx = next(
        (idx for idx, line in enumerate(lines) if line.strip() == _DAILY_TIMELINE_HEADING), None
    )
    legacy_idx = next(
        (idx for idx, line in enumerate(lines) if line.strip() == _DAILY_ARCHIVE_LEGACY_HEADING), None
    )
    timeline_body = ""
    if timeline_idx is not None:
        end = next(
            (idx for idx in range(timeline_idx + 1, len(lines)) if lines[idx].startswith("## ")),
            len(lines),
        )
        timeline_body = "\n".join(lines[timeline_idx + 1:end])
    legacy_body = ""
    if legacy_idx is not None:
        start = legacy_idx + 1
        while start < len(lines) and not lines[start].strip():
            start += 1
        if start < len(lines) and lines[start].strip().startswith("```") and lines[start].strip().endswith("text"):
            closing = lines[start].strip()[:-4]
            close_idx = next(
                (idx for idx in range(start + 1, len(lines)) if lines[idx].strip() == closing),
                None,
            )
            if close_idx is not None:
                legacy_body = "\n".join(lines[start + 1:close_idx])
        else:
            end = next(
                (idx for idx in range(legacy_idx + 1, len(lines)) if lines[idx].startswith("## ")),
                len(lines),
            )
            legacy_body = "\n".join(lines[legacy_idx + 1:end])
    blocks, leftover = _split_timeline_blocks(timeline_body, day)
    legacy = legacy_body.strip()
    if leftover:
        legacy = "\n\n".join(part for part in (legacy, leftover) if part)
    return blocks, legacy


def _merge_timeline_blocks(
    existing: list[tuple[str, str]], additions: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    merged = list(existing)
    seen = {_block_signature(block) for _, block in existing}
    for key, block in additions:
        signature = _block_signature(block)
        if signature in seen:
            continue
        seen.add(signature)
        merged.append((key, block))
    merged.sort(key=lambda item: item[0])
    return merged


def _merge_legacy_text(existing: str, candidate: str) -> str:
    existing = existing.strip()
    candidate = candidate.strip()
    if not candidate:
        return existing
    if not existing:
        return candidate
    if candidate in existing:
        return existing
    return f"{existing}\n\n{candidate}"


def _render_daily_archive(day: str, blocks: list[tuple[str, str]], legacy: str) -> str:
    parts = [
        "---",
        f'title: "{day} 完整会话时间线"',
        f'date: "{day}"',
        "tags:",
        "  - history/daily",
        "---",
        "",
        f"# {day} 完整会话时间线",
        "",
        f"> 关联：[[daily/{day}]] · [[history/INDEX]]",
        "> 来源：amem 全来源会话归档。按北京时间排列，保留原始顺序，已清洗系统包装并脱敏。",
    ]
    if legacy:
        fence = "`" * max(3, 1 + max((len(match[0]) for match in re.finditer(r"`+", legacy)), default=0))
        parts.extend(["", _DAILY_ARCHIVE_LEGACY_HEADING, "", f"{fence}text\n{legacy}\n{fence}"])
    timeline = [_DAILY_TIMELINE_HEADING]
    if blocks:
        timeline.extend(["", "\n\n".join(block for _, block in sorted(blocks, key=lambda item: item[0]))])
    parts.extend(["", "\n".join(timeline)])
    return "\n".join(parts).rstrip("\n") + "\n"


def _daily_inline_body(path: Path) -> str:
    """Return old inline timeline body, or empty when absent/already replaced by an archive embed."""
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    heading_idx = next((idx for idx, line in enumerate(lines) if line.strip() == _DAILY_TIMELINE_HEADING), None)
    if heading_idx is None:
        return ""
    end = next((idx for idx in range(heading_idx + 1, len(lines)) if lines[idx].startswith("## ")), len(lines))
    body = "\n".join(lines[heading_idx + 1:end]).strip()
    if not body or "![[history/daily/" in body:
        return ""
    return body


def _archive_daily_conversations(
    repo: Path,
    conversations_by_day: dict[str, list[tuple[str, str]]],
    days: Iterable[str],
    *,
    allow_create: bool,
) -> int:
    """Merge conversation timelines into history/daily and replace inline daily sections with an embed.

    Full-source runs may create archives. Partial runs only merge into an existing archive (or
    rescue an old inline body) so they never shrink a previously complete day.
    """
    archived = 0
    for day in sorted(set(days) | set(conversations_by_day)):
        daily_path = repo / "daily" / f"{day}.md"
        archive_path = repo / "history" / "daily" / f"{day}.md"
        inline = _daily_inline_body(daily_path)
        if not daily_path.is_file() and not inline:
            continue
        if not allow_create and not archive_path.is_file() and not inline:
            continue
        existing_blocks, existing_legacy = _read_daily_archive(archive_path, day)
        additions = list(conversations_by_day.get(day, []))
        legacy_blocks, legacy_raw = _parse_legacy_inline(inline, day)
        blocks = _merge_timeline_blocks(existing_blocks, additions + legacy_blocks)
        legacy = _merge_legacy_text(existing_legacy, legacy_raw)
        if not blocks and not legacy:
            continue

        content = _render_daily_archive(day, blocks, legacy)
        archive_changed = (
            not archive_path.is_file()
            or archive_path.read_text(encoding="utf-8", errors="replace") != content
        )
        if archive_changed:
            atomic_write_text(archive_path, content)
        daily_text = daily_path.read_text(encoding="utf-8", errors="replace") if daily_path.is_file() else ""
        already_linked = f"![[history/daily/{day}]]" in daily_text
        if not archive_changed and already_linked and not inline:
            continue
        archived += 1

        embed = (
            f"![[history/daily/{day}]]\n\n"
            f"> 入口：[[history/daily/{day}|完整会话时间线]]"
        )
        replace_daily_section(_DAILY_TIMELINE_HEADING, embed, date=day, memory_repo=repo, at_end=True)
    return archived


def _write_history_index(repo: Path, entries: list[tuple[str, str, str]]) -> Path:
    index_path = repo / "history" / "INDEX.md"
    # A bounded or partial run must retain items outside its source/date scope.
    pattern = re.compile(r"^- `(\d{4}-\d{2}-\d{2})` · \*\*([^*]+)\*\* · \[\[history/([^/]+)/\d{4}-\d{2}-\d{2}-([^\]]+)\]\]")
    indexed = {}
    if index_path.is_file():
        for order, line in enumerate(index_path.read_text(encoding="utf-8").splitlines()):
            match = pattern.match(line)
            if match:
                day, agent, folder, short_id = match.groups()
                indexed.setdefault((folder, short_id), (f"{day}T00:00:00", f"{999999999-order:09d}", line))
    for item in entries:
        match = pattern.match(item[2])
        if match:
            indexed[match[3], match[4]] = item
    entries = list(indexed.values())
    header = (
        "---\n"
        'title: "AI Conversation History Index"\n'
        "tags:\n"
        "  - history/index\n"
        "---\n\n"
        "# AI Conversation History Index\n\n"
        "- 本地 AI 对话历史归档（Antigravity / Codex / Claude Code / Cursor / DSH / OpenClaw），已自动脱敏与去噪，仅作事实检索与回溯。\n\n"
        "## Entries\n"
    )
    entries_sorted = sorted(entries, key=lambda item: (item[0], item[1]), reverse=True)
    body = "\n".join(item[2] for item in entries_sorted)
    atomic_write_text(index_path, header + ("\n" + body if body else "") + "\n")
    return index_path


def sync_history(
    *,
    sources: Iterable[str] = ALL_SOURCES,
    since: str | None = None,
    home: Path | None = None,
    tb_data_dir: Path | None = None,
    memory_repo: Path | str | None = None,
    cleanup=None,
) -> dict[str, Any]:
    repo = resolve_memory_repo(memory_repo)
    # This lock is distinct from the per-note lock used inside the refresh.
    with _RepoLock(repo / "history"):
        return _sync_history(sources=sources, since=since, home=home, tb_data_dir=tb_data_dir,
                             memory_repo=repo, cleanup=cleanup)


_TB_ARTIFACT_EXTS = {".md", ".txt"}
_TB_ARTIFACT_MAX_BYTES = 256 * 1024


def _collect_tb_pipeline_artifacts(tb_data_dir: Path, repo: Path, *, since: str | None = None) -> list[tuple[Path, str, str]]:
    """Stage redacted TB pipeline step report artifacts (.md/.txt) under tasks/artifacts/ for amem distill."""
    artifacts_root = tb_data_dir / "artifacts"
    if not artifacts_root.is_dir():
        return []
    pipelines_dir = tb_data_dir / "pipelines"
    staged: list[tuple[Path, str, str]] = []

    for pl_dir in sorted(artifacts_root.iterdir()):
        if not pl_dir.is_dir() or not pl_dir.name.startswith("pl-"):
            continue
        proj = ""
        pl_meta = pipelines_dir / f"{pl_dir.name}.json"
        if pl_meta.is_file():
            try:
                meta = json.loads(pl_meta.read_text(encoding="utf-8", errors="replace"))
                ws = meta.get("workspace") if isinstance(meta, dict) else ""
                if ws:
                    proj = project_slug(ws)
            except (OSError, json.JSONDecodeError):
                pass

        for art in sorted(pl_dir.iterdir()):
            if not art.is_file() or art.name.startswith("."):
                continue
            if art.suffix.lower() not in _TB_ARTIFACT_EXTS:
                continue
            try:
                metadata = art.stat()
                day = datetime.fromtimestamp(metadata.st_mtime).date().isoformat()
                if (since and day < since) or not 0 < metadata.st_size <= _TB_ARTIFACT_MAX_BYTES:
                    continue
                raw_text = art.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if not raw_text:
                continue

            safe_text = redact_text(raw_text)
            dest = repo / "tasks" / "artifacts" / pl_dir.name / f"{art.stem}.md"
            header = f"# {pl_dir.name} / {art.name}\n\n> source: `{art}`"
            if proj:
                header += f" · project: `[[projects/{proj}]]`"
            content = f"{header}\n\n{safe_text}\n"
            if not dest.is_file() or dest.read_text(encoding="utf-8", errors="replace") != content:
                atomic_write_text(dest, content)
            staged.append((dest, proj, day))
    return staged


def _sync_history(
    *,
    sources: Iterable[str] = ALL_SOURCES,
    since: str | None = None,
    home: Path | None = None,
    tb_data_dir: Path | None = None,
    memory_repo: Path | str | None = None,
    cleanup=None,
) -> dict[str, Any]:
    chosen = tuple(dict.fromkeys(str(s).strip().lower() for s in sources if str(s).strip()))
    invalid = [s for s in chosen if s not in ALL_SOURCES]
    if invalid:
        raise ValueError(f"不支持的来源: {', '.join(invalid)}（可选: {', '.join(ALL_SOURCES)}）")
    if since and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
        raise ValueError(f"--since 格式必须为 YYYY-MM-DD: {since}")

    resolved_home = Path(home).expanduser().resolve() if home else Path.home()
    resolved_tb = Path(tb_data_dir).expanduser().resolve() if tb_data_dir else (resolved_home / ".tb")
    repo = resolve_memory_repo(memory_repo)
    repo.mkdir(parents=True, exist_ok=True)

    counts_by_source: dict[str, int] = {s: 0 for s in chosen}
    tb_sessions: dict[str, str] = {}
    daily_days: set[str] = set()
    workspaces_by_day: dict[str, set[str]] = {}
    pending_sources: list[tuple[Path, str, str]] = []

    if "tb" in chosen:
        tb_count, tb_sessions, tb_days, tb_ws_by_day = _sync_tb_tasks(resolved_tb, repo, since=since, pending_sources=pending_sources)
        counts_by_source["tb"] = tb_count
        daily_days.update(tb_days)
        for day, ws_set in tb_ws_by_day.items():
            workspaces_by_day.setdefault(day, set()).update(ws_set)

    from amem.openclaw import collect_openclaw

    collectors = {
        "antigravity": partial(collect_antigravity, resolved_home, task_sessions=tb_sessions),
        "codex": partial(collect_codex, resolved_home),
        "claude": partial(collect_claude, resolved_home, task_sessions=tb_sessions),
        "cursor": partial(collect_cursor, resolved_home),
        "dsh": partial(collect_dsh, resolved_home, task_sessions=tb_sessions),
        "openclaw": partial(collect_openclaw, resolved_home),
    }
    work = [(f"amem 清洗 {name} 会话", collect) for name, collect in collectors.items() if name in chosen]
    groups = cleanup(work) if cleanup else [collect() for _, collect in work]
    all_records = [record for group in groups for record in group]

    # Sort chronologically so daily note entries appear in clean time order.
    all_records.sort(key=lambda r: (r.day, r.updated_at, r.conv_id))
    conversations_by_day: dict[str, list[tuple[str, str]]] = {}
    artifacts_by_day: dict[str, list[Artifact]] = {}

    index_entries: list[tuple[str, str, str]] = []
    for rec in all_records:
        rel_path = Path("history") / rec.agent / f"{rec.day}-{rec.short_id}.md"
        full_path = repo / rel_path
        fallback = _to_local_dt(rec.updated_at)
        turns = rec.turns or ([ConversationTurn("preview", rec.preview)] if rec.preview else [])
        for turn in turns:
            moment = _to_local_dt(turn.timestamp) or fallback
            if moment is None:
                continue
            day = moment.date().isoformat()
            if since and day < since:
                continue
            body = redact_text(_clean_dialogue_text(turn.text)).strip()
            if not body:
                continue
            source = rel_path.with_suffix("").as_posix()
            role = {"user": "我", "assistant": "AI", "preview": "会话摘要"}.get(turn.role, turn.role)
            precision = "" if turn.timestamp else " · 会话更新时间"
            actor = f"TB/{rec.agent}" if rec.task_id else rec.agent
            if rec.agent != "openclaw":
                key, block = _render_timeline_block(
                    moment, actor, role, source, body, precision=precision
                )
                conversations_by_day.setdefault(day, []).append((key, block))
            if turn.role == "assistant":
                artifacts_by_day.setdefault(day, []).extend(collect_artifacts(body, source))
            if rec.workspace:
                workspaces_by_day.setdefault(day, set()).add(rec.workspace)
        if since and rec.day < since:
            continue
        atomic_write_text(full_path, _render_conversation_note(rec))
        if rec.agent == "openclaw":
            older = repo / "history" / rec.agent / f"????-??-??-{rec.short_id}.md"
            for stale in full_path.parent.glob(older.name):
                if stale != full_path:
                    stale.unlink()

        rel_stem = rel_path.with_suffix("").as_posix()
        proj = project_slug(rec.workspace)
        if rec.turns:
            pending_sources.append((full_path, proj, rec.day))
        daily_summary = _daily_conversation_summary(rec)
        proj_tag = f" · [[projects/{proj}]]" if proj else ""
        index_line = (
            f"- `{rec.day}` · **{rec.agent}** · [[{rel_stem}]] · {one_line_summary(daily_summary, 160)}"
            f"{proj_tag} `[{len(rec.turns)} turns]`"
        )
        index_entries.append((rec.updated_at, rec.conv_id, index_line))

        rec_dt = _to_local_dt(rec.updated_at)
        rec_hm = rec_dt.strftime("%H:%M") if rec_dt else None
        details = _extract_process_details(rec)
        record_daily_activity(
            f"{rec.agent}:{rec.short_id}",
            daily_summary,
            agent=rec.agent,
            workspace=rec.workspace or None,
            link=f"[[{rel_stem}]]",
            details=[*details, f"TB：[[tasks/{rec.task_id}]]"] if rec.task_id else details,
            date=rec.day,
            at_time=rec_hm,
            section="## 人机对话与产物",
            memory_repo=repo,
        )
        counts_by_source[rec.agent] += 1
        daily_days.add(rec.day)
        if rec.workspace:
            workspaces_by_day.setdefault(rec.day, set()).add(rec.workspace)

    daily_days.update(conversations_by_day)
    full_conversation_refresh = set(chosen) >= set(ALL_SOURCES) - {"tb"}
    archived_daily_days = _archive_daily_conversations(
        repo,
        conversations_by_day,
        daily_days,
        allow_create=full_conversation_refresh,
    )
    if full_conversation_refresh:
        for day, rows in sorted(conversations_by_day.items()):
            replace_daily_section("## 交付物清单", render_artifacts(artifacts_by_day.get(day, [])), date=day, memory_repo=repo)

    git_days_updated = 0
    git_heading = "## 代码改动与提交统计"
    for day in sorted(daily_days):
        ws_list = sorted(workspaces_by_day.get(day, set()))
        if not ws_list:
            continue
        reports = collect_git_report(ws_list, day)
        rendered = render_git_section(reports)
        if rendered:
            daily_path = repo / "daily" / f"{day}.md"
            if not full_conversation_refresh and daily_path.is_file():
                daily = daily_path.read_text(encoding="utf-8")
                section = re.search(rf"(?m)^{git_heading}\n([\s\S]*?)(?=^## |\Z)", daily)
                if section:
                    updated = {report["project"] for report in reports}
                    retained = [
                        match.group() for match in re.finditer(
                            r"(?m)^- \*\*\[\[projects/([^\]]+)\]\]\*\*[^\n]*(?:\n  [^\n]*)*",
                            section.group(1),
                        ) if match.group(1) not in updated
                    ]
                    if retained:
                        rendered += "\n" + "\n".join(retained)
            replace_daily_section(git_heading, rendered, date=day, memory_repo=repo)
            git_days_updated += 1

    from amem.knowledge import queue_sources

    tb_artifacts_staged = 0
    if "tb" in chosen:
        artifact_sources = _collect_tb_pipeline_artifacts(resolved_tb, repo, since=since)
        pending_sources.extend(artifact_sources)
        tb_artifacts_staged = len(artifact_sources)

    queued = queue_sources(repo, pending_sources)
    index_path = _write_history_index(repo, index_entries)
    return {
        "queued_for_extraction": queued,
        "tb_pipeline_artifacts": tb_artifacts_staged,
        "memory_repo": str(repo),
        "history_index": str(index_path),
        "counts": counts_by_source,
        "total_conversations": sum(v for k, v in counts_by_source.items() if k != "tb"),
        "tb_tasks": counts_by_source.get("tb", 0),
        "tb_transcripts": sum(bool(rec.task_id and rec.turns) for rec in all_records if not since or rec.day >= since),
        "days_updated": sorted(daily_days),
        "git_days_updated": git_days_updated,
        "daily_archive_days": archived_daily_days,
        "inline_conversation_days": 0,
    }
