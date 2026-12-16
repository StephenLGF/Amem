"""Optional owner-only Elasticsearch profile for the canonical local Vault."""

from __future__ import annotations

import base64
import json
import os
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from amem.elastic import ElasticConfigError, _ElasticClient, _validate_base_url

_ALLOWED_URL = "http://127.0.0.1:19200"
_MAX_CONFIG_BYTES = 16 * 1024
_MAX_API_KEY = 8192


def _invalid() -> ElasticConfigError:
    # Do not interpolate file contents or let JSON exceptions disclose them.
    return ElasticConfigError("invalid private local ES client configuration")


def _open_config(home: Path) -> bytes:
    if os.name == "nt":
        from amem.win_private import check, open_file
        path = home.resolve() / ".local/share/amem-es/client.json"
        check(path)
        check(path.parent, directory=True)
        with os.fdopen(open_file(path), "rb") as source:
            return source.read(_MAX_CONFIG_BYTES + 1)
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


def _credential(home: Path) -> dict[str, str] | None:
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
    return _validate_profile(config)


def _validate_profile(config: Any) -> dict[str, str]:
    if not isinstance(config, dict):
        raise _invalid()
    if set(config) == {"url", "api_key"} and config["url"] == _ALLOWED_URL:
        key = config["api_key"]
        if (isinstance(key, str) and 1 <= len(key) <= _MAX_API_KEY
                and all(33 <= ord(c) <= 126 for c in key)):
            return config
    if set(config) == {"url", "username", "password"}:
        url, username, password = (config[k] for k in ("url", "username", "password"))
        if (all(isinstance(x, str) for x in (url, username, password))
                and 1 <= len(url) <= 1024
                and 1 <= len(username) <= 200 and ":" not in username
                and 1 <= len(password) <= 1024
                and not any(ord(c) < 32 or ord(c) == 127 for c in username + password)):
            try:
                if _validate_base_url(url) == url:
                    return config
            except ElasticConfigError:
                pass
    raise _invalid()


def for_repo(repo: Path, backend: Any) -> Any:
    """Prefer an explicit process setting, even a blank disable override."""

    if "AMEM_ES_URL" in os.environ:
        return backend
    home = Path.home()
    if repo.resolve() != (home / "agent-memory").resolve():
        return backend
    profile = _credential(home)
    if profile is None:
        return backend

    # Keep credentials out of object fields and all public result contracts.
    class _LocalClient(_ElasticClient):
        def _auth_headers(self) -> dict[str, str]:
            if "api_key" in profile:
                return {"Authorization": "ApiKey " + profile["api_key"]}
            value = (profile["username"] + ":" + profile["password"]).encode("utf-8")
            return {"Authorization": "Basic " + base64.b64encode(value).decode("ascii")}

    class _Backend:
        @staticmethod
        def enabled() -> bool:
            return True

        @staticmethod
        def rebuild(documents, *, alias: str):
            return _LocalClient(profile["url"], alias=alias).rebuild(documents)

        @staticmethod
        def sync(documents, *, alias: str):
            return _LocalClient(profile["url"], alias=alias).sync(documents)

        @staticmethod
        def upsert(documents, *, alias: str):
            return _LocalClient(profile["url"], alias=alias).upsert(documents)

        @staticmethod
        def search(query: str, *, alias: str, **kwargs):
            return _LocalClient(profile["url"], alias=alias).search(query, **kwargs)

        @staticmethod
        def search_ranked(query: str, *, alias: str, **kwargs):
            return _LocalClient(profile["url"], alias=alias).search_ranked(query, **kwargs)

    return _Backend()
