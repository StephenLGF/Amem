"""Opaque stable IDs for exact distillation selection."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat

MAX_FRONTMATTER_BYTES = 8192
_NATIVE_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,255}\Z")
_SOURCE_ID = re.compile(r"src_[a-f0-9]{64}\Z")


def source_id(repo: Path, path: str) -> str | None:
    rel = PurePosixPath(path)
    if rel.is_absolute() or len(rel.parts) < 2 or rel.as_posix() != path or ".." in rel.parts:
        return None
    if rel.parts[0] != "history":
        identity = ["path", path]
    else:
        if len(rel.parts) != 3 or rel.suffix != ".md":
            return None
        agent = rel.parts[1]
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", agent):
            return None
        try:
            base = repo.resolve(strict=True)
            match = base.joinpath(*rel.parts)
            if any(parent.is_symlink() for parent in (match.parent, match.parent.parent)):
                return None
            if not stat.S_ISREG(match.lstat().st_mode):
                return None
            with os.fdopen(os.open(match, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as fd:
                if not stat.S_ISREG(os.fstat(fd.fileno()).st_mode):
                    return None
                raw = fd.read(MAX_FRONTMATTER_BYTES)
            sections = raw.splitlines(keepends=True)
            if not sections or sections[0].rstrip() != b"---":
                return None
            end = next(i for i, line in enumerate(sections[1:], 1)
                       if line in (b"---\n", b"---\r\n"))
            header = b"".join(sections[1:end]).decode("utf-8")
        except (OSError, StopIteration, UnicodeError):
            return None
        identifiers = re.findall(r"^id:[ \t]*([^\r\n]*)", header, re.M)
        agents = re.findall(r"^agent:[ \t]*([^\r\n]*)", header, re.M)
        if len(identifiers) != 1 or len(agents) > 1:
            return None
        def scalar(x):
            x = x.strip()
            if len(x) >= 2 and x[0] == x[-1] and x[0] in "\"'":
                return x[1:-1]
            return x
        native = scalar(identifiers[0])
        if agents and scalar(agents[0]) != agent:
            return None
        if agent == "dsh":
            native = native.removeprefix("session-")
        if not _NATIVE_ID.fullmatch(native):
            return None
        identity = [agent, native]
    return "src_" + hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def exact_path(repo, rows, requested_id, project=""):
    if not _SOURCE_ID.fullmatch(requested_id):
        raise ValueError("无效的 source_id")
    matches = [row for row in rows if source_id(repo, row["path"]) == requested_id]
    if len(matches) > 1:
        raise ValueError("source_id 对应多条来源，已停止；请先处理归档别名")
    if not matches or matches[0]["state"] != "pending" or (project and matches[0]["project"] != project):
        raise ValueError("找不到匹配的待提炼 source_id")
    return matches[0]["path"], matches[0]["fingerprint"]
