"""Incremental Feishu group chat collector & high-signal extractor for amem (via lark-cli)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from amem.docs_index import (
    _HISTORY_URL_RE,
    docs_index_path,
    infer_doc_kind,
    register_doc,
)
from amem.redact import redact_text
from amem.store import (
    _RepoLock,
    _upsert_section_block,
    atomic_write_text,
    one_line_summary,
    record_daily_activity,
    resolve_memory_repo,
)

DEFAULT_STATE_DIR = Path.home() / "Library" / "Application Support" / "amem"
DEFAULT_STATE_FILE = DEFAULT_STATE_DIR / "feishu-sync-state.json"
DEFAULT_CONFIG_FILE = DEFAULT_STATE_DIR / "feishu-chats.json"

_TRIVIAL_ACK_RE = re.compile(
    r"^(?:收到|好的|好哒|好滴|好|嗯+|ok+|okay|yes|thx|thanks|谢谢|感谢|辛苦了?|明白|了解|知道了?|已处理|已反馈|已完成|已看|没问题|可以|行|棒|赞|\+1|1|👍|👌|🙏)+[!！。.~～\s]*$",
    re.IGNORECASE,
)

_DEFAULT_PROJECT_HINTS: tuple[tuple[str, str], ...] = (
    ("大疆", "plugin-test-manager"),
    ("dji", "plugin-test-manager"),
    ("测试管理", "plugin-test-manager"),
    ("test_manager", "plugin-test-manager"),
    ("apps", "apps"),
    ("runtime", "apps"),
    ("proxima", "proxima"),
    ("team", "proxima"),
)

LarkRunner = Callable[[list[str]], dict[str, Any]]


def find_lark_cli() -> str:
    env_bin = os.environ.get("AMEM_LARK_CLI", "").strip()
    if env_bin and Path(env_bin).expanduser().is_file():
        return str(Path(env_bin).expanduser())
    found = shutil.which("lark-cli")
    if found:
        return found
    nvm_candidates = sorted(Path.home().glob(".nvm/versions/node/*/bin/lark-cli"), reverse=True)
    for cand in nvm_candidates:
        if cand.is_file():
            return str(cand)
    for fallback in ("/opt/homebrew/bin/lark-cli", "/usr/local/bin/lark-cli"):
        if Path(fallback).is_file():
            return fallback
    raise FileNotFoundError("未找到 lark-cli 可执行文件，请安装或设置 AMEM_LARK_CLI 环境变量")


def default_lark_runner(args: list[str]) -> dict[str, Any]:
    binary = find_lark_cli()
    env = os.environ.copy()
    bin_dir = str(Path(binary).parent)
    if bin_dir not in env.get("PATH", ""):
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    proc = subprocess.run(
        [binary, *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    stdout = proc.stdout.strip()
    if proc.returncode != 0:
        detail = proc.stderr.strip() or stdout or f"exit {proc.returncode}"
        raise RuntimeError(f"lark-cli {' '.join(args[:3])} 失败: {detail}")
    if not stdout:
        return {}
    return json.loads(stdout)


def load_feishu_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or DEFAULT_CONFIG_FILE
    base = {
        "ignore_chat_ids": [],
        "ignore_name_patterns": [],
        "only_chat_ids": [],
        "chat_projects": {},
        "exclude_muted": False,
    }
    if not path.is_file():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            base.update(raw)
    except (OSError, json.JSONDecodeError):
        pass
    return base


def load_feishu_state(state_path: Path | None = None) -> dict[str, Any]:
    path = state_path or DEFAULT_STATE_FILE
    if not path.is_file():
        return {"chats": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw.setdefault("chats", {})
            return raw
    except (OSError, json.JSONDecodeError):
        pass
    return {"chats": {}}


def save_feishu_state(state: dict[str, Any], state_path: Path | None = None) -> Path:
    path = state_path or DEFAULT_STATE_FILE
    atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    return path


def parse_since_arg(since: str | None, *, default_days: int = 7, now: datetime | None = None) -> datetime:
    ref = now or datetime.now().astimezone()
    raw = str(since or "").strip()
    if not raw:
        return (ref - timedelta(days=default_days)).replace(hour=0, minute=0, second=0, microsecond=0)
    m = re.fullmatch(r"(\d+)\s*([dh])", raw.lower())
    if m:
        val = int(m.group(1))
        if m.group(2) == "d":
            return (ref - timedelta(days=val)).replace(hour=0, minute=0, second=0, microsecond=0)
        return ref - timedelta(hours=val)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return datetime.fromisoformat(f"{raw}T00:00:00").replace(tzinfo=ref.tzinfo)
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=ref.tzinfo)


def _parse_msg_time(raw: Any, tz: Any) -> tuple[str, str]:
    """Return (YYYY-MM-DD, HH:MM) from lark-cli message create_time."""
    text = str(raw or "").strip()
    if not text:
        now = datetime.now(tz)
        return now.strftime("%Y-%m-%d"), now.strftime("%H:%M")
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", text)
    if m:
        return m.group(1), m.group(2)
    if text.isdigit():
        ts = int(text)
        if ts > 10**11:
            ts //= 1000
        dt = datetime.fromtimestamp(ts, tz=tz)
        return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")
    now = datetime.now(tz)
    return now.strftime("%Y-%m-%d"), now.strftime("%H:%M")


def _to_iso_start(cursor_time: str, tz: Any) -> str:
    text = str(cursor_time or "").strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2}))?", text)
    if m:
        sec = m.group(3) or "00"
        dt = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}:{sec}").replace(tzinfo=tz)
        # Step back 1 minute to avoid missing same-minute messages (deduped via seen_ids).
        return (dt - timedelta(minutes=1)).isoformat(timespec="seconds")
    return datetime.now(tz).isoformat(timespec="seconds")


def get_current_user(runner: LarkRunner = default_lark_runner) -> dict[str, str]:
    payload = runner(["auth", "status"])
    user = (payload.get("identities") or {}).get("user") or {}
    if not user.get("available"):
        raise RuntimeError("lark-cli user 身份不可用，请先运行 `lark-cli auth login`")
    return {
        "open_id": str(user.get("openId") or "").strip(),
        "name": str(user.get("userName") or "").strip(),
    }


def list_joined_chats(
    *,
    exclude_muted: bool = False,
    runner: LarkRunner = default_lark_runner,
) -> list[dict[str, Any]]:
    args = ["im", "+chat-list", "--as", "user", "--sort", "active_time", "--page-size", "100", "--page-all", "--format", "json"]
    if exclude_muted:
        args.append("--exclude-muted")
    payload = runner(args)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    chats = data.get("chats") if isinstance(data, dict) else []
    if not isinstance(chats, list):
        return []
    return [c for c in chats if isinstance(c, dict) and c.get("chat_id")]


def _infer_project(chat_name: str, chat_id: str, config: dict[str, Any]) -> str | None:
    mapping = config.get("chat_projects") if isinstance(config.get("chat_projects"), dict) else {}
    if chat_id in mapping and str(mapping[chat_id]).strip():
        return str(mapping[chat_id]).strip()
    low = chat_name.lower()
    for pat, proj in mapping.items():
        if pat and str(pat).lower() in low and str(proj).strip():
            return str(proj).strip()
    for pat, proj in _DEFAULT_PROJECT_HINTS:
        if pat in low:
            return proj
    return None


def _is_trivial_text(text: str) -> bool:
    stripped = re.sub(r"@\S+\s*", "", text).strip()
    if len(stripped) < 6:
        return True
    return bool(_TRIVIAL_ACK_RE.fullmatch(stripped))


_DISCUSSION_SIGNAL_RE = re.compile(
    r"(?i)(?:需求|缺陷|故障|异常|报错|修复|方案|排期|评审|验收|回归|阻塞|风险|"
    r"决定|结论|待办|行动项|负责人|接口|字段|权限|配置|上线|发布|合并|部署|"
    r"流水线|测试|用例|数据库|索引|事务|分支|提交|回滚|复盘|根因|"
    r"\b(?:PR|MR|BUG|TODO|FIXME|P[0-3]|API|CI|CD)\b|"
    r"[`'\"]?[A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|go|java|sql|md|ya?ml|json)\b|"
    r"[!！]\d+\b)"
)
_CONTEXT_MAX_AGE = timedelta(hours=2)
_CONTEXT_MAX_CHARS = 500


def is_substantive_discussion(text: str) -> bool:
    """Recognize technical/requirement content without relying on mentions or URLs."""
    if _is_trivial_text(text):
        return False
    return bool(_DISCUSSION_SIGNAL_RE.search(text))


def _message_time(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    try:
        stamp = float(text) / (1000 if text.isdigit() and len(text) > 10 else 1)
        return datetime.fromtimestamp(stamp).astimezone()
    except (ValueError, OverflowError, OSError):
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.replace(tzinfo=datetime.now().astimezone().tzinfo) if dt.tzinfo is None else dt
    except ValueError:
        return None


def select_discussion_turns(turns: list[Any]) -> list[Any]:
    """Keep full matching turns plus nearby conversational context, not filler.

    OpenClaw stores the same high-signal rule for groups as for Feishu messages.
    Neighbours provide useful short answers such as a version or reviewer name;
    standalone acknowledgements and chatter remain excluded.
    """
    keep: set[int] = set()
    times = [_message_time(getattr(turn, "timestamp", "")) for turn in turns]
    for index, turn in enumerate(turns):
        if getattr(turn, "role", "") != "user" or not is_substantive_discussion(getattr(turn, "text", "")):
            continue
        keep.add(index)
        pivot = times[index]
        neighbour = index + 1
        if not 0 <= neighbour < len(turns):
            continue
        # Only an actual human discussion anchors group context. Automated
        # assistant reports do not qualify just because they mention tests.
        if getattr(turns[neighbour], "role", "") == "user":
            continue
        text = getattr(turns[neighbour], "text", "")
        if _is_trivial_text(text) or len(text) > _CONTEXT_MAX_CHARS:
            continue
        if pivot and times[neighbour] and abs((times[neighbour] - pivot).total_seconds()) > _CONTEXT_MAX_AGE.total_seconds():
            continue
        keep.add(neighbour)
    return [turn for index, turn in enumerate(turns) if index in keep]


def _attach_discussion_context(raw_msgs: list[Any], classified: list[dict[str, Any] | None]) -> None:
    """Classify nearby context once, even when an earlier sync already saw it."""
    for index, item in enumerate(classified):
        if not item:
            continue
        pivot = _message_time(item["create_time"])
        for direction in (-1, 1):
            neighbour = index + direction
            if not 0 <= neighbour < len(raw_msgs):
                continue
            candidate = raw_msgs[neighbour]
            if not isinstance(candidate, dict) or candidate.get("deleted"):
                continue
            content = str(candidate.get("content") or "").strip()
            if _is_trivial_text(content) or len(content) > _CONTEXT_MAX_CHARS:
                continue
            ctime = _message_time(candidate.get("create_time"))
            if ctime and pivot and abs((ctime - pivot).total_seconds()) > _CONTEXT_MAX_AGE.total_seconds():
                continue
            existing = classified[neighbour]
            if existing is not None:
                if "context" not in existing["signals"]:
                    existing["signals"].append("context")
                continue
            sender = candidate.get("sender") if isinstance(candidate.get("sender"), dict) else {}
            safe = redact_text(content)
            classified[neighbour] = {
                "message_id": str(candidate.get("message_id") or "").strip(),
                "create_time": str(candidate.get("create_time") or "").strip(),
                "msg_type": str(candidate.get("msg_type") or "text"),
                "sender_id": str(sender.get("id") or "").strip(),
                "sender_name": str(sender.get("name") or sender.get("id") or "unknown").strip(),
                "content": safe,
                "snippet": one_line_summary(safe, 220),
                "urls": _extract_urls(content),
                "signals": ["context"],
                "app_link": str(candidate.get("message_app_link") or "").strip(),
            }


def _extract_urls(text: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for raw in _HISTORY_URL_RE.findall(text or ""):
        url = raw.rstrip(".,;:)]}>*`")
        base = url.split("?", 1)[0]
        if base not in seen:
            seen.add(base)
            urls.append(url)
    return urls


def classify_message(
    msg: dict[str, Any],
    *,
    user_open_id: str,
    user_name: str,
) -> dict[str, Any] | None:
    """Return structured high-signal payload for a Feishu message, or None if noise."""
    if msg.get("deleted"):
        return None
    msg_type = str(msg.get("msg_type") or "").strip().lower()
    if msg_type in {"system", "sticker"}:
        return None

    content = str(msg.get("content") or "").strip()
    if not content:
        return None

    sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
    sender_id = str(sender.get("id") or "").strip()
    sender_name = str(sender.get("name") or sender_id or "unknown").strip()
    mentions = msg.get("mentions") if isinstance(msg.get("mentions"), list) else []

    urls = _extract_urls(content)
    mentioned_me = False
    if user_open_id and any(str(m.get("id") or "") == user_open_id for m in mentions if isinstance(m, dict)):
        mentioned_me = True
    elif user_name and (
        f"@{user_name}" in content
        or any(str(m.get("name") or "") == user_name for m in mentions if isinstance(m, dict))
    ):
        mentioned_me = True

    from_me = bool(user_open_id and sender_id == user_open_id)
    trivial = _is_trivial_text(content)

    signals: list[str] = []
    if urls:
        signals.append("doc_link")
    if mentioned_me and not trivial:
        signals.append("mention_me")
    if from_me and not trivial:
        signals.append("from_me")
    if is_substantive_discussion(content):
        signals.append("discussion")

    if not signals:
        return None

    return {
        "message_id": str(msg.get("message_id") or "").strip(),
        "create_time": str(msg.get("create_time") or "").strip(),
        "msg_type": msg_type or "text",
        "sender_id": sender_id,
        "sender_name": sender_name,
        "content": redact_text(content),
        "snippet": one_line_summary(redact_text(content), 220),
        "urls": urls,
        "signals": signals,
        "app_link": str(msg.get("message_app_link") or "").strip(),
    }


def _inbox_path(day: str, repo: Path) -> Path:
    return repo / "inbox" / "feishu" / f"{day}.md"


def _write_inbox_items(
    repo: Path,
    day: str,
    chat_name: str,
    chat_id: str,
    items: list[dict[str, Any]],
) -> Path:
    path = _inbox_path(day, repo)
    section = f"## {chat_name} (`{chat_id}`)"
    template = (
        "---\n"
        f'date: "{day}"\n'
        "tags:\n"
        "  - inbox/feishu\n"
        "---\n\n"
        f"# 飞书群高信号线索 ({day})\n\n"
        "> 自动去噪归档（文档/PR 链接、需求/代码讨论、决策结论及必要上下文；不入 Vault Git）。\n"
    )
    with _RepoLock(repo):
        text = path.read_text(encoding="utf-8") if path.is_file() else template
        for item in items:
            mid = item["message_id"]
            hm = item["hm"]
            badge = "/".join(
                {"doc_link": "文档链接", "mention_me": "@我", "from_me": "我发言", "discussion": "有效讨论", "context": "讨论上下文"}.get(s, s)
                for s in item["signals"]
            )
            link_part = f" [原消息]({item['app_link']})" if item.get("app_link") else ""
            body = "\n".join("> " + line for line in item["content"].splitlines())
            bullet = f"- `{hm}` · **{item['sender_name']}** · `{badge}`{link_part} `[msg:{mid}]`\n{body}"
            # Full messages end at the next message bullet, not at indented
            # daily-note sub-bullets. Update the complete body in place.
            pattern = re.compile(
                rf"(?ms)^- `[^\n]*\[msg:{re.escape(mid)}\][^\n]*\n"
                rf"(?:>[^\n]*(?:\n|$))*"
            )
            text, count = pattern.subn(bullet + "\n", text)
            if not count:
                text, _ = _upsert_section_block(text, section, [bullet])
        atomic_write_text(path, text)
    return path


def sync_feishu_chats(
    *,
    since: str | None = None,
    chat_filters: list[str] | None = None,
    exclude_muted: bool | None = None,
    links_only: bool = False,
    max_chats: int = 0,
    page_limit: int = 5,
    dry_run: bool = False,
    memory_repo: Path | str | None = None,
    state_path: Path | None = None,
    config_path: Path | None = None,
    runner: LarkRunner = default_lark_runner,
    now: datetime | None = None,
    cleanup=None,
) -> dict[str, Any]:
    """Incrementally sync joined Feishu group chats into amem (docs/INDEX.md, inbox/feishu/, daily/)."""
    ref_now = now or datetime.now().astimezone()
    tz = ref_now.tzinfo
    repo = resolve_memory_repo(memory_repo)
    config = load_feishu_config(config_path)
    state = load_feishu_state(state_path)
    user = get_current_user(runner)
    user_open_id = user["open_id"]
    user_name = user["name"]

    use_exclude_muted = bool(config.get("exclude_muted", False)) if exclude_muted is None else bool(exclude_muted)
    all_chats = list_joined_chats(exclude_muted=use_exclude_muted, runner=runner)

    ignore_ids = set(str(x) for x in config.get("ignore_chat_ids", []) if x)
    ignore_pats = [str(x).lower() for x in config.get("ignore_name_patterns", []) if x]
    only_ids = set(str(x) for x in config.get("only_chat_ids", []) if x)
    explicit_filters = [str(f).strip().lower() for f in (chat_filters or []) if str(f).strip()]

    target_chats: list[dict[str, Any]] = []
    skipped_chats: list[str] = []
    for chat in all_chats:
        cid = str(chat.get("chat_id") or "")
        cname = str(chat.get("name") or cid)
        if chat.get("chat_status") not in (None, "", "normal"):
            skipped_chats.append(cname)
            continue
        if explicit_filters:
            if not any(f in cid.lower() or f in cname.lower() for f in explicit_filters):
                continue
        else:
            if only_ids and cid not in only_ids:
                skipped_chats.append(cname)
                continue
            if cid in ignore_ids or any(p in cname.lower() for p in ignore_pats):
                skipped_chats.append(cname)
                continue
        target_chats.append(chat)

    if max_chats > 0:
        target_chats = target_chats[:max_chats]

    default_since_dt = parse_since_arg(since, default_days=7, now=ref_now)
    explicit_since = bool(since and str(since).strip())

    idx_path = docs_index_path(repo)
    existing_docs_text = idx_path.read_text(encoding="utf-8", errors="replace") if idx_path.is_file() else ""

    chats_state: dict[str, Any] = state.setdefault("chats", {})
    total_messages_scanned = 0
    total_signals = 0
    docs_added: list[dict[str, Any]] = []
    daily_updates: list[dict[str, Any]] = []
    inbox_files: set[str] = set()
    chat_reports: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for chat in target_chats:
        cid = str(chat["chat_id"])
        cname = str(chat.get("name") or cid)
        cstate = chats_state.get(cid) if isinstance(chats_state.get(cid), dict) else {}
        seen_ids = set(cstate.get("seen_ids") or [])

        if explicit_since or not cstate.get("last_create_time"):
            start_iso = default_since_dt.isoformat(timespec="seconds")
        else:
            start_iso = _to_iso_start(str(cstate["last_create_time"]), tz)

        try:
            resp = runner([
                "im",
                "+chat-messages-list",
                "--as",
                "user",
                "--chat-id",
                cid,
                "--start",
                start_iso,
                "--order",
                "asc",
                "--page-size",
                "50",
                "--page-all",
                "--page-limit",
                str(max(1, page_limit)),
                "--no-reactions",
                "--format",
                "json",
            ])
        except Exception as exc:
            errors.append({"chat_id": cid, "chat_name": cname, "error": str(exc)})
            continue

        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        raw_msgs = data.get("messages") if isinstance(data, dict) else []
        if not isinstance(raw_msgs, list):
            raw_msgs = []

        needs_classification = [
            isinstance(msg, dict) and str(msg.get("message_id") or "").strip() not in seen_ids
            for msg in raw_msgs
        ]

        def clean_messages():
            classified = [
                classify_message(msg, user_open_id=user_open_id, user_name=user_name)
                if needed else None
                for msg, needed in zip(raw_msgs, needs_classification)
            ]
            if not links_only:
                _attach_discussion_context(raw_msgs, classified)
            return classified

        try:
            if cleanup and any(needs_classification):
                classified_messages, = cleanup([("amem 清洗飞书增量消息", clean_messages)])
            else:
                classified_messages = clean_messages()
        except ValueError as exc:
            errors.append({"chat_id": cid, "chat_name": cname, "error": str(exc)})
            continue

        proj = _infer_project(cname, cid, config)
        by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
        latest_time = str(cstate.get("last_create_time") or "")
        new_seen: list[str] = list(cstate.get("seen_ids") or [])
        new_signal_ids: set[str] = set()

        for msg, classified in zip(raw_msgs, classified_messages):
            if not isinstance(msg, dict):
                continue
            mid = str(msg.get("message_id") or "").strip()
            ctime = str(msg.get("create_time") or "").strip()
            if ctime and ctime > latest_time:
                latest_time = ctime
            total_messages_scanned += 1
            is_new = mid not in seen_ids if mid else True
            if mid:
                seen_ids.add(mid)
                if is_new:
                    new_seen.append(mid)
            if not classified or not is_new:
                continue
            if links_only and "doc_link" not in classified["signals"]:
                continue
            # Context is retained beside its new signal, but is not itself a
            # new discussion for the daily note or the sync counters.
            if classified["signals"] == ["context"]:
                continue
            if mid:
                new_signal_ids.add(mid)

            day, hm = _parse_msg_time(ctime, tz)
            classified["day"] = day
            classified["hm"] = hm
            classified["chat_id"] = cid
            classified["chat_name"] = cname
            by_day[day].append(classified)
            total_signals += 1

            for url in classified["urls"]:
                base_url = url.split("?", 1)[0]
                if base_url in existing_docs_text or url in existing_docs_text:
                    continue
                kind = infer_doc_kind(url)
                clean_label = re.sub(r"https?://\S+", "", classified["snippet"]).strip() or kind
                doc_title = f"{cname} · {one_line_summary(clean_label, 50)}"
                entry_info = {
                    "title": doc_title,
                    "location": url,
                    "kind": kind,
                    "role": "ref",
                    "project": proj,
                    "chat_name": cname,
                    "sender": classified["sender_name"],
                    "day": day,
                }
                if not dry_run:
                    register_doc(
                        doc_title,
                        url,
                        kind=kind,
                        role="ref",
                        summary=f"飞书群「{cname}」{classified['sender_name']} 分享：{one_line_summary(classified['snippet'], 120)}",
                        project=proj,
                        source=f"飞书群「{cname}」({day})",
                        agent="feishu-sync",
                        memory_repo=repo,
                    )
                existing_docs_text += "\n" + url
                docs_added.append(entry_info)

        # Rewrite relevant older context in place without reporting it as new.
        for index, item in enumerate(classified_messages):
            if not item or item.get("message_id") in new_signal_ids:
                continue
            mid = str(item.get("message_id") or "")
            # Only newly discovered discussion context needs an older rewrite.
            # Already classified signals/docs were persisted on their own run.
            if not mid or item["signals"] != ["context"]:
                continue
            if not any(
                other and other.get("message_id") in new_signal_ids
                for other in classified_messages[max(0, index - 1):index + 2]
            ):
                continue
            day, hm = _parse_msg_time(str(item["create_time"]), tz)
            item.update(day=day, hm=hm, chat_id=cid, chat_name=cname)
            by_day[day].append(item)

        if not links_only and by_day:
            for day, items in sorted(by_day.items()):
                if not dry_run:
                    p = _write_inbox_items(repo, day, cname, cid, items)
                    inbox_files.add(str(p))
                    fresh = [i for i in items if i["message_id"] in new_signal_ids]
                    mentions_cnt = sum(1 for i in fresh if "mention_me" in i["signals"])
                    me_cnt = sum(1 for i in fresh if "from_me" in i["signals"])
                    links_cnt = sum(len(i["urls"]) for i in fresh)
                    discussion_cnt = sum(1 for i in fresh if "discussion" in i["signals"])
                    parts = []
                    if mentions_cnt:
                        parts.append(f"@我 {mentions_cnt} 条")
                    if me_cnt:
                        parts.append(f"我发言 {me_cnt} 条")
                    if links_cnt:
                        parts.append(f"文档/PR 链接 {links_cnt} 个")
                    if discussion_cnt:
                        parts.append(f"有效讨论 {discussion_cnt} 条")
                    headline = f"飞书群「{cname}」高信号动态（{'、'.join(parts)}）"
                    details = [f"{i['hm']} {i['sender_name']}：{one_line_summary(i['snippet'], 140)}" for i in fresh[-3:]]
                    if fresh:
                        record_daily_activity(
                            f"feishu:{cid}:{day}",
                            headline,
                            agent="feishu",
                            project=proj,
                            link=f"[[inbox/feishu/{day}]]",
                            details=details,
                            date=day,
                            at_time=fresh[-1]["hm"],
                            section="## 飞书群动态与线索",
                            memory_repo=repo,
                        )
                fresh = [i for i in items if i["message_id"] in new_signal_ids]
                if not fresh:
                    continue
                daily_updates.append({
                    "day": day,
                    "chat_id": cid,
                    "chat_name": cname,
                    "project": proj,
                    "count": len([i for i in items if i["message_id"] in new_signal_ids]),
                    "samples": [f"{i['hm']} {i['sender_name']}: {one_line_summary(i['snippet'], 90)}" for i in items if i["message_id"] in new_signal_ids][-3:],
                })

        if latest_time or not cstate.get("last_create_time"):
            chats_state[cid] = {
                "name": cname,
                "last_create_time": latest_time or ref_now.strftime("%Y-%m-%d %H:%M"),
                "seen_ids": new_seen[-80:],
            }

        chat_reports.append({
            "chat_id": cid,
            "name": cname,
            "project": proj,
            "messages_fetched": len(raw_msgs),
            "signals": len(new_signal_ids),
            "doc_links": sum(len(i["urls"]) for i in classified_messages if i and i["message_id"] in new_signal_ids),
            "mentions": sum(1 for i in classified_messages if i and i["message_id"] in new_signal_ids and "mention_me" in i["signals"]),
            "from_me": sum(1 for i in classified_messages if i and i["message_id"] in new_signal_ids and "from_me" in i["signals"]),
        })

    if not dry_run:
        state["user_open_id"] = user_open_id
        state["user_name"] = user_name
        state["last_sync"] = ref_now.isoformat(timespec="seconds")
        save_feishu_state(state, state_path)

    return {
        "dry_run": dry_run,
        "links_only": links_only,
        "user": user,
        "total_joined_chats": len(all_chats),
        "chats_scanned": len(target_chats),
        "chats_skipped": len(skipped_chats),
        "messages_scanned": total_messages_scanned,
        "signals_matched": total_signals,
        "docs_added_count": len(docs_added),
        "docs_added": docs_added,
        "daily_updates": daily_updates,
        "inbox_files": sorted(inbox_files),
        "active_chats": [c for c in chat_reports if c["signals"] > 0],
        "quiet_chats_count": sum(1 for c in chat_reports if c["signals"] == 0),
        "errors": errors,
        "state_path": str(state_path or DEFAULT_STATE_FILE),
    }
