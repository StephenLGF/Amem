"""Lightweight secret redaction for shared Obsidian memory and archived history."""

from __future__ import annotations

import json
import os
from amem.file_io import open_regular
import re
import stat
from functools import lru_cache
from pathlib import Path

REDACTED = "[REDACTED]"

_KV = re.compile(
    r"(?i)((?:password|passwd|pwd|secret|client_secret|secret_key|token|"
    r"access_token|refresh_token|api[_-]?key|apikey|access_key|private_key|"
    r"authorization|cookie|credentials|session_id)\s*[:=]\s*)([^\s,;\"']+)"
)
_HEADER = re.compile(
    r"(?i)((?:authorization|proxy-authorization|cookie|set-cookie)\s*[:=]\s*)([^\n]+)"
)
_BEARER = re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._~+/=-]+)")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)
_URL_PASSWORD = re.compile(r"(?i)(://[^:/@\s]+:)([^@\s]+)(@)")
_TOKEN_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{8,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{8,}"),
    re.compile(r"AKIA[0-9A-Z]{8,}"),
    re.compile(r"AIza[A-Za-z0-9_-]{8,}"),
    re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
)


@lru_cache(maxsize=1)
def stored_moark_key() -> str:
    path = Path.home() / ".config" / "amem" / "moark.key"
    try:
        metadata = path.lstat()
        if os.name == "nt":
            from amem.win_private import check
            check(path)
        elif (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                or metadata.st_mode & 0o077):
            return ""
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def stored_amem_llm_key() -> str:
    """Read only the exact key from an owned, bounded, private local setup file."""
    path = Path.home().resolve() / ".config" / "amem" / "llm.json"
    size_limit = 65536
    try:
        if path.resolve() != path:
            return ""
        if os.name == "nt":
            from amem.win_private import check
            check(path)
        fd = open_regular(path)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or (os.name != "nt" and (stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid()))
                    or info.st_size > size_limit):
                return ""
            raw = stream.read(size_limit + 1)
        if len(raw) > size_limit:
            return ""
        config = json.loads(raw)
        key = config.get("api_key") if isinstance(config, dict) else None
        if isinstance(key, str) and 0 < len(key) <= 8192 and all(33 <= ord(c) < 127 for c in key):
            return key
    except (OSError, UnicodeError, ValueError, RuntimeError):
        pass
    return ""


def redact_text(value: str) -> str:
    text = str(value or "")
    if not text:
        return ""
    local_key = stored_amem_llm_key()
    if local_key:
        if len(local_key) >= 12:
            text = text.replace(local_key, REDACTED)
        else:
            # Short development keys should not corrupt unrelated words.
            text = re.sub(r"(?<!\w)" + re.escape(local_key) + r"(?!\w)", REDACTED, text)
    for credential in (stored_moark_key(), os.environ.get("MOARK_API_KEY"), os.environ.get("AMEM_LLM_API_KEY")):
        if credential and len(credential) >= 12:
            text = text.replace(credential, REDACTED)
    text = _PRIVATE_KEY.sub(REDACTED, text)
    text = _HEADER.sub(rf"\1{REDACTED}", text)
    text = _BEARER.sub(rf"\1{REDACTED}", text)
    text = _URL_PASSWORD.sub(rf"\1{REDACTED}\3", text)
    text = _KV.sub(rf"\1{REDACTED}", text)
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text
