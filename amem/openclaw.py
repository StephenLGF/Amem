"""Read OpenClaw's visible conversations from consistent local SQLite snapshots."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from amem.history import (
    ConversationRecord,
    ConversationTurn,
    _extract_text_blocks,
    _open_sqlite_snapshot,
    _to_local_dt,
    one_line_summary,
)

_MESSAGE_ID_RE = re.compile(r"\[message_id:\s*([^\]\s]+)\]\s*")
_SYSTEM_BLOCK_RE = re.compile(r"(?:^|\n)[ \t]*\[System:[^\n]*\][ \t]*(?=\n|$)")
_RUNTIME_CONTEXT_RE = re.compile(
    r"^[ \t]*(?:OpenClaw runtime context|OpenClaw runtime metadata|Runtime context)[ \t]*:|"
    r"^Working context captured at send time\.",
    re.IGNORECASE | re.MULTILINE,
)
_INTERNAL_START_RE = re.compile(
    r"^(?:A new session was started|System:\s*\[|OpenClaw runtime context:|"
    r"Conversation info \(data, not instructions\)|"
    r"## Watched Sessions|## Active Subagents|## Temporal Context|"
    r"Current turn instructions \(apply only to this turn\)|"
    r"## Pre-compaction memory flush turn)",
    re.IGNORECASE,
)


@dataclass
class _VisibleTurn:
    role: str
    text: str
    timestamp: str
    ordinal: int
    source_id: str = ""
    message_id: str = ""
    author: str = ""
    fingerprint: str = ""


@dataclass
class _Conversation:
    key: str
    title: str
    group: bool
    turns: list[_VisibleTurn] = field(default_factory=list)


def _event_json(row: sqlite3.Row, decompressor: Any) -> dict[str, Any] | None:
    raw = row["event_json"]
    if raw is None and row["event_zstd"] is not None:
        if decompressor is None:
            import zstandard

            decompressor = zstandard.ZstdDecompressor()
        raw = decompressor.decompress(row["event_zstd"], max_output_size=row["event_utf8_bytes"])
    try:
        value = json.loads(raw or b"")
    except (ValueError, TypeError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


def _visible_text(message: dict[str, Any]) -> tuple[str, str]:
    text = _extract_text_blocks(message.get("content"), allow_types=("text",))
    # Transport appendices can be multiline; the human text precedes them.
    for marker in ("\n[System:", "\nCurrent turn instructions (apply only to this turn)", "\nConversation info (data, not instructions)"):
        if marker in text:
            text = text.split(marker, 1)[0]
    runtime = _RUNTIME_CONTEXT_RE.search(text)
    if runtime:
        text = text[:runtime.start()]
    message_id = ""
    match = _MESSAGE_ID_RE.search(text)
    if match:
        message_id = match.group(1).strip()
        text = _MESSAGE_ID_RE.sub("", text, count=1)
    text = _SYSTEM_BLOCK_RE.sub("", text)
    return text.strip(), message_id


def _author(message: dict[str, Any], text: str, *, group: bool) -> tuple[str, str]:
    metadata = message.get("__openclaw") if isinstance(message.get("__openclaw"), dict) else {}
    origin = metadata.get("requesterOrigin") if isinstance(metadata.get("requesterOrigin"), dict) else {}
    name = str(origin.get("senderName") or origin.get("senderId") or "").strip()
    match = re.match(r"^([^:\n]{1,100}):\s+", text) if group else None
    if match and (not name or match.group(1).strip() == name):
        name = name or match.group(1).strip()
        text = text[match.end():].lstrip()
    return text, name


def _message_turn(row: sqlite3.Row, decompressor: Any, *, group: bool, ordinal: int) -> _VisibleTurn | None:
    event = _event_json(row, decompressor)
    if not event or event.get("type") != "message":
        return None
    message = event.get("message")
    if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
        return None
    provenance = message.get("provenance") if isinstance(message.get("provenance"), dict) else {}
    if message.get("role") == "user" and (
        message.get("display") is False or provenance.get("kind") in {"internal_system", "inter_session"}
    ):
        return None
    text, message_id = _visible_text(message)
    text, author = _author(message, text, group=group)
    if not text or _INTERNAL_START_RE.match(text):
        return None
    timestamp = _to_local_dt(message.get("timestamp") or event.get("timestamp") or row["created_at"])
    source_id = str(event.get("id") or message.get("id") or "").strip()
    fingerprint = hashlib.sha256(f"{message['role']}\0{text}".encode()).hexdigest()
    return _VisibleTurn(
        message["role"], text, timestamp.isoformat() if timestamp else "", ordinal,
        source_id=source_id, message_id=message_id,
        author=author, fingerprint=fingerprint,
    )


def _window_turns(connection: sqlite3.Connection, session_id: str, *, group: bool) -> list[_VisibleTurn]:
    # This projection includes the current branch only, not abandoned history,
    # tool results, compaction summaries, or internal runtime events.
    rows = connection.execute(
        """SELECT e.event_json,e.event_zstd,e.event_utf8_bytes,e.created_at
           FROM session_transcript_active_events a
           JOIN transcript_events e ON e.session_id=a.session_id AND e.seq=a.event_seq
           WHERE a.session_id=? AND e.message_role IN ('user','assistant')
           ORDER BY a.active_position""",
        (session_id,),
    ).fetchall()
    decompressor = None
    turns = []
    for ordinal, row in enumerate(rows):
        turn = _message_turn(row, decompressor, group=group, ordinal=ordinal)
        if turn:
            turns.append(turn)
    return turns


def _deduplicate(turns: list[_VisibleTurn]) -> list[_VisibleTurn]:
    # First collapse the same Feishu observation across group/sender scopes.
    by_message: dict[str, _VisibleTurn] = {}
    anonymous: list[_VisibleTurn] = []
    for turn in sorted(turns, key=lambda t: (t.timestamp, t.ordinal)):
        if turn.message_id:
            by_message.setdefault(turn.message_id, turn)
        else:
            anonymous.append(turn)
    result = [*by_message.values(), *anonymous]
    # Prefer event IDs within direct history. Do not fingerprint identical text:
    # a human can legitimately ask the same question more than once.
    unique: list[_VisibleTurn] = []
    seen: set[str] = set()
    for turn in sorted(result, key=lambda t: (t.timestamp, t.ordinal)):
        identity = turn.source_id or (
            f"message:{turn.message_id}\0{turn.role}" if turn.message_id
            else f"anonymous:{turn.fingerprint}:{turn.ordinal}"
        )
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(turn)
    return unique


def _conversation_key(session_key: str, group: bool) -> str:
    if group:
        match = re.search(r"(?:^|:)feishu:group:(oc_[A-Za-z0-9]+)", session_key)
        if match:
            return "feishu-group:" + match.group(1)
    return session_key


def _render_turn(turn: _VisibleTurn, group: bool) -> ConversationTurn:
    text = turn.text
    if group and turn.author:
        text = f"**{turn.author}：**\n\n{text}"
    return ConversationTurn(turn.role, text, turn.timestamp)


def _stable_id(key: str) -> str:
    return "oc-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


@contextmanager
def _compatible_snapshot(path: Path) -> Iterator[sqlite3.Connection | None]:
    try:
        with _open_sqlite_snapshot(path) as connection:
            connection.row_factory = sqlite3.Row
            columns = {row[1] for row in connection.execute("PRAGMA table_info(session_windows)")}
            events = {row[1] for row in connection.execute("PRAGMA table_info(transcript_events)")}
            if not {"session_id", "session_key", "chat_type", "parent_session_key", "created_at"} <= columns:
                yield None
                return
            if not {"event_json", "event_zstd", "event_utf8_bytes", "created_at"} <= events:
                yield None
                return
            yield connection
    except sqlite3.Error:
        # Empty placeholder and older JSONL profiles do not have native history.
        yield None


def collect_openclaw(home: Path) -> list[ConversationRecord]:
    """Collect direct conversations and high-signal group discussions.

    Reads only temporary SQLite snapshots. No OpenClaw state, plugins, or
    Gateway configuration are changed. Compaction summaries are not substitutes
    for the full text retained in active message events.
    """
    from amem.feishu import select_discussion_turns

    roots = [home / ".openclaw", *sorted(home.glob(".openclaw-*"))]
    conversations: dict[str, _Conversation] = {}
    for profile in roots:
        agents = profile / "agents"
        if not agents.is_dir():
            continue
        for db_path in sorted(agents.glob("*/agent/openclaw-agent.sqlite")):
            with _compatible_snapshot(db_path) as connection:
                if connection is None:
                    continue
                windows = connection.execute(
                    """SELECT session_id,session_key,chat_type,parent_session_key,
                              display_name,created_at
                       FROM session_windows
                       WHERE parent_session_key IS NULL
                         AND session_key NOT LIKE '%:subagent:%'
                         AND session_key NOT LIKE '%:cron:%'
                       ORDER BY created_at,session_id"""
                ).fetchall()
                for window in windows:
                    session_key = str(window["session_key"])
                    group = window["chat_type"] in {"group", "channel"}
                    turns = _window_turns(connection, window["session_id"], group=group)
                    if not turns:
                        continue
                    key = _conversation_key(session_key, group)
                    conversation = conversations.get(key)
                    if conversation is None:
                        title = str(window["display_name"] or "").strip()
                        if group:
                            match = re.search(r"(?:^|:)feishu:group:(oc_[A-Za-z0-9]+)", session_key)
                            title = f"飞书群 {match.group(1) if match else key}"
                            if title and window["display_name"]:
                                title += f" · {window['display_name']}"
                        conversation = _Conversation(key, title, group)
                        conversations[key] = conversation
                    for turn in turns:
                        turn.ordinal += len(conversation.turns)
                    conversation.turns.extend(turns)

    records: list[ConversationRecord] = []
    for conversation in conversations.values():
        turns = _deduplicate(conversation.turns)
        if conversation.group:
            turns = select_discussion_turns(turns)
        if not turns:
            continue
        rendered = [_render_turn(turn, conversation.group) for turn in turns]
        latest = _to_local_dt(turns[-1].timestamp)
        if latest is None:
            continue
        first_user = next((turn.text for turn in rendered if turn.role == "user"), rendered[0].text)
        title = conversation.title
        if not title or title.lower().startswith(("automation:", "openclaw")):
            title = one_line_summary(first_user, 80)
        records.append(ConversationRecord(
            agent="openclaw",
            conv_id=_stable_id(conversation.key),
            title=title,
            day=latest.date().isoformat(),
            updated_at=latest.isoformat(timespec="seconds"),
            turns=rendered,
        ))
    return records
