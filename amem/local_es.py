"""Optional owner-only Elasticsearch profile for the canonical local Vault."""

from __future__ import annotations

import json
import os
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from amem.elastic import ElasticConfigError, _ElasticClient

_ALLOWED_URL = "http://127.0.0.1:19200"
_MAX_CONFIG_BYTES = 16 * 1024
_MAX_API_KEY = 8192


def _invalid() -> ElasticConfigError:
    # Do not interpolate file contents or let JSON exceptions disclose them.
    return ElasticConfigError("invalid private local ES client configuration")


def _open_config(home: Path) -> bytes:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    directory = getattr(os, "O_DIRECTORY", None)
    if nofollow is None or directory is None:
        raise _invalid()
    common = os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0)
    owner = os.getuid()
    with ExitStack() as descriptors:
        # A descriptor chain constrains all descendants even if directory
        # names are replaced concurrently with symlinks.
        parent = os.open(home.resolve(), common | directory)
        descriptors.callback(os.close, parent)
        for part in (".local", "share", "amem-es"):
            parent = os.open(part, common | directory, dir_fd=parent)
            descriptors.callback(os.close, parent)
            metadata = os.fstat(parent)
            if metadata.st_uid != owner or stat.S_IMODE(metadata.st_mode) & 0o022:
                raise _invalid()
        named = os.stat("client.json", dir_fd=parent, follow_symlinks=False)
        _validate_file(named, owner)
        fd = os.open("client.json", common | getattr(os, "O_NONBLOCK", 0), dir_fd=parent)
        try:
            _validate_file(os.fstat(fd), owner)
            with os.fdopen(fd, "rb") as source:
                fd = -1
                return source.read(_MAX_CONFIG_BYTES + 1)
        finally:
            if fd >= 0:
                os.close(fd)


def _validate_file(metadata: os.stat_result, owner: int) -> None:
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != owner
            or metadata.st_nlink != 1 or stat.S_IMODE(metadata.st_mode) != 0o600):
        raise _invalid()


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _invalid()
        result[key] = value
    return result


def _credential(home: Path) -> str | None:
    try:
        payload = _open_config(home)
    except FileNotFoundError:
        return None
    except ElasticConfigError:
        raise
    except (OSError, RuntimeError):
        raise _invalid() from None
    if len(payload) > _MAX_CONFIG_BYTES:
        raise _invalid()
    try:
        config = json.loads(payload.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise _invalid() from None
    if not isinstance(config, dict) or set(config) != {"url", "api_key"} or config["url"] != _ALLOWED_URL:
        raise _invalid()
    key = config["api_key"]
    if (not isinstance(key, str) or not 1 <= len(key) <= _MAX_API_KEY
            or any(not 33 <= ord(character) <= 126 for character in key)):
        raise _invalid()
    return key


def for_repo(repo: Path, backend: Any) -> Any:
    """Prefer an explicit process setting, even a blank disable override."""

    if "AMEM_ES_URL" in os.environ:
        return backend
    home = Path.home()
    if repo.resolve() != (home / "agent-memory").resolve():
        return backend
    key = _credential(home)
    if key is None:
        return backend

    # Keep credentials out of object fields and all public result contracts.
    class _LocalClient(_ElasticClient):
        def _auth_headers(self) -> dict[str, str]:
            return {"Authorization": "ApiKey " + key}

    class _Backend:
        @staticmethod
        def enabled() -> bool:
            return True

        @staticmethod
        def rebuild(documents, *, alias: str):
            return _LocalClient(_ALLOWED_URL, alias=alias).rebuild(documents)

        @staticmethod
        def sync(documents, *, alias: str):
            return _LocalClient(_ALLOWED_URL, alias=alias).sync(documents)

        @staticmethod
        def search(query: str, *, alias: str, **kwargs):
            return _LocalClient(_ALLOWED_URL, alias=alias).search(query, **kwargs)

        @staticmethod
        def search_ranked(query: str, *, alias: str, **kwargs):
            return _LocalClient(_ALLOWED_URL, alias=alias).search_ranked(query, **kwargs)

    return _Backend()
