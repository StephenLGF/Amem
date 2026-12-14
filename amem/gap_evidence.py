"""Only source-gap fallback: verified local code or one explicitly authorized document."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import time
from urllib.parse import urlsplit

from amem.store import _query_lexical_terms

MAX_FILE = 128 * 1024
MAX_TOTAL = 4 * 1024 * 1024
MAX_GIT_LIST = 512 * 1024
CODE_SUFFIXES = frozenset(
    ".py .pyi .js .jsx .mjs .cjs .ts .tsx .vue .svelte .java .kt .scala .go .rs .swift .c .h .cpp .hpp .cs .rb .php .sql".split()
)
PRIVATE_PATH = re.compile(r"(?i)(?:secret|credential|password|private|vendor|node_modules|build|dist|target|fixtures)")
PRIVATE_LINE = re.compile(
    r"(?i)-----BEGIN|(?:password|passwd|token|api[_ -]?key|authorization|cookie|secret|credential)s?[\"']?\s*[:=]"
    r"|(?:sk-|gh[pousr]_|xox[baprs]-|AKIA|AIza)[A-Za-z0-9_-]{8,}"
)
DOC_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)?(?:feishu\.cn|larksuite\.com)\Z")
DOC_PATH = re.compile(r"/(?:docx|docs|wiki)/[A-Za-z0-9]{8,128}/?\Z")


def _bounded_command(argv, *, cwd=None, env=None, maximum, timeout):
    """Read only bounded stdout, no shell, stdin or forwarded stderr."""
    deadline = time.monotonic() + timeout
    try:
        with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            try:
                with selectors.DefaultSelector() as ready:
                    ready.register(process.stdout, selectors.EVENT_READ)
                    payload = bytearray()
                    while True:
                        left = deadline - time.monotonic()
                        if left <= 0 or not ready.select(left):
                            return None
                        block = os.read(process.stdout.fileno(), min(65536, maximum + 1 - len(payload)))
                        if not block:
                            break
                        payload.extend(block)
                        if len(payload) > maximum:
                            return None
                    left = deadline - time.monotonic()
                    if left <= 0 or process.wait(timeout=left) != 0:
                        return None
                    return bytes(payload)
            finally:
                if process.poll() is None:
                    process.kill()
    except (OSError, subprocess.TimeoutExpired):
        return None


def _approved_code_root(value: str, *, user_supplied: bool) -> Path | None:
    if not value or not Path(value).expanduser().is_absolute():
        return None
    try:
        root = Path(value).expanduser().resolve(strict=True)
        if not root.is_dir() or root in {Path.home().resolve(), Path(root.anchor)}:
            return None
        if not user_supplied:
            allowed = set()
            for item in os.environ.get("AMEM_QUERY_CODE_ROOTS", "").split(os.pathsep):
                if item and Path(item).expanduser().is_absolute():
                    try:
                        allowed.add(Path(item).expanduser().resolve(strict=True))
                    except (OSError, RuntimeError):
                        pass
            if root not in allowed:
                return None
        marker = root / ".git"
        if marker.is_symlink() or not (marker.is_dir() or marker.is_file()):
            return None
        return root
    except (OSError, RuntimeError, ValueError):
        return None


def _read_code_file(root: Path, relative: str, budget: int) -> bytes | None:
    path = root / relative
    try:
        if path.resolve(strict=True) != path:
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode) or not 0 < meta.st_size <= min(MAX_FILE, budget):
                return None
            # src_fd itself is never left open on a read/encoding exception.
            with os.fdopen(fd, "rb", closefd=False) as source:
                data = source.read(min(MAX_FILE, budget) + 1)
            return data if len(data) <= min(MAX_FILE, budget) and b"\0" not in data else None
        finally:
            os.close(fd)
    except (OSError, RuntimeError, ValueError):
        return None


def code_evidence(repository: str, query: str, limit: int, *, user_supplied: bool = False) -> list[dict]:
    root = _approved_code_root(repository, user_supplied=user_supplied)
    terms = list(dict.fromkeys(t for t in _query_lexical_terms(query[:300]) if len(t) >= 3))[:8]
    if root is None or not terms or limit <= 0:
        return []
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull})
    listed = _bounded_command(
        ["git", "--no-pager", "-c", "core.fsmonitor=false", "ls-files", "-z", "--cached"],
        cwd=root, env=env, maximum=MAX_GIT_LIST, timeout=2,
    )
    if not listed:
        return []
    paths = []
    for item in listed.split(b"\0"):
        try:
            relative = item.decode("utf-8")
        except UnicodeError:
            continue
        path = Path(relative)
        if (not relative or path.is_absolute() or path.suffix.casefold() not in CODE_SUFFIXES
                or any(part.startswith(".") or PRIVATE_PATH.search(part) for part in path.parts)
                or any(ord(ch) < 32 for ch in relative)):
            continue
        paths.append(relative)
    paths = sorted(set(paths), key=lambda item: (-sum(t in item.casefold() for t in terms), item))[:600]
    rows = []
    budget = MAX_TOTAL
    deadline = time.monotonic() + 2.0
    for relative in paths:
        if budget <= 0 or time.monotonic() >= deadline:
            break
        data = _read_code_file(root, relative, budget)
        if not data:
            continue
        budget -= len(data)
        try:
            lines = data.decode("utf-8").splitlines()
        except UnicodeError:
            continue
        if any("-----BEGIN" in line for line in lines):
            continue
        best = None
        for line_no, line in enumerate(lines, 1):
            if not 0 < len(line.strip()) <= 300 or PRIVATE_LINE.search(line):
                continue
            low = (relative + " " + line).casefold()
            direct = sum(t in line.casefold() for t in terms)
            covered = sum(t in low for t in terms)
            if direct and (covered == len(terms) or covered >= min(2, len(terms))):
                score = (covered, direct, -line_no)
                if best is None or score > best[0]:
                    best = (score, line_no, line.rstrip())
        if best:
            score, line_no, quote = best
            rows.append((score, relative, line_no, quote))
    rows.sort(key=lambda r: tuple(-x for x in r[0]) + (r[1],))
    return [
        {"source": f"{root.name}/{relative}:{line}", "text": quote, "quote": quote,
         "source_kind": "local_code", "line": line}
        for _, relative, line, quote in rows[:min(limit, 4)]
    ]


def _document_url(value: str) -> str | None:
    if not isinstance(value, str) or len(value) > 2048 or any(ord(ch) < 33 for ch in value):
        return None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if (url.scheme != "https" or not url.hostname or url.netloc != url.hostname
            or not DOC_HOST.fullmatch(url.hostname) or not DOC_PATH.fullmatch(url.path)):
        return None
    return f"https://{url.hostname}{url.path.rstrip('/')}"


def document_evidence(url: str, query: str, *, user_supplied: bool = False) -> list[dict]:
    url = _document_url(url)
    if not url:
        return []
    if not user_supplied and url not in {
        _document_url(item) for item in os.environ.get("AMEM_QUERY_DOCUMENTS", "").split()
    }:
        return []
    terms = [t for t in _query_lexical_terms(query[:300]) if len(t) >= 3 and re.fullmatch(r"[\w-]+", t)][:4]
    if not terms:
        return []
    try:
        from amem.feishu import find_lark_cli

        raw = _bounded_command(
            [find_lark_cli(), "docs", "+fetch", "--as", "user", "--doc", url, "--doc-format", "markdown",
             "--scope", "keyword", "--keyword", "|".join(terms)],
            maximum=512 * 1024, timeout=8,
        )
        if not raw:
            return []
        response = json.loads(raw)
        if response.get("ok") is not True:
            return []
        doc = response.get("data", {}).get("document", {})
        body = doc.get("content")
        if not isinstance(body, str) or "-----BEGIN" in body:
            return []
        excerpt = [line.strip() for line in body.splitlines()
                   if 0 < len(line.strip()) <= 300 and not PRIVATE_LINE.search(line)
                   and any(term in line.casefold() for term in terms)][:3]
        return [
            {"source": url, "text": line, "quote": line, "source_kind": "requirement_or_design_document"}
            for line in excerpt
        ]
    except (OSError, RuntimeError, UnicodeError, ValueError, TypeError, AttributeError):
        return []
