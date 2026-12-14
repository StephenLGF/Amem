"""Controlled, evidence-first acquisition for model-assisted knowledge answers.

The model may select sources, but it cannot supply facts to be remembered. Only
bytes/text returned by an allowed source are ingested; the normal distillation
pipeline remains responsible for verifying quotations before creating facts.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import re
import socket
import sqlite3
import ssl
import time
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

from amem.live_evidence import collect_live
from amem.redact import redact_text
from amem.store import atomic_write_text, project_slug

MAX_SOURCES = 2
MAX_RETRIES = 1
MAX_REDIRECTS = 3
MAX_RESPONSE_BYTES = 1_000_000
FETCH_TIMEOUT = 12

_URL_IN_TEXT = re.compile(r"(?i)\b(?:https?|file|javascript|data):[^\s<>\[\]｜`\"']+")
_HTTP_IN_TEXT = re.compile(r"(?i)\bhttps?://[^\s<>\[\]｜`\"']+")


class FetchError(ValueError):
    """A readable fetch/validation error with an explicit retry policy."""

    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def _clean_url(value: object) -> str:
    return str(value or "").strip().rstrip(".,;:!?，。；！？)]}>）】")


def _host_addresses(hostname: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolution seam used by tests; every resolved address must be public."""
    try:
        return [ipaddress.ip_address(hostname)]
    except ValueError:
        try:
            rows = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise FetchError("来源域名无法解析", retryable=True) from exc
        addresses = []
        for row in rows:
            try:
                addresses.append(ipaddress.ip_address(row[4][0]))
            except (ValueError, IndexError, TypeError):
                continue
        return list(dict.fromkeys(addresses))


def _is_public_unicast(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Apply explicit non-public checks as well as is_global across Python versions."""
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
        and getattr(address, "ipv4_mapped", None) is None
    )


def _validate_destination(
    url: str,
) -> tuple[str, str, list[ipaddress.IPv4Address | ipaddress.IPv6Address]]:
    """Validate a URL and return the exact resolved addresses allowed for it."""
    if not isinstance(url, str) or not url or len(url) > 4096:
        raise FetchError("来源 URL 无效")
    if any(ord(char) < 32 or ord(char) == 127 for char in url) or "\\" in url:
        raise FetchError("来源 URL 含有非法控制字符")
    try:
        parsed = urlsplit(url)
        # Accessing port also validates it.
        _ = parsed.port
    except ValueError as exc:
        raise FetchError("来源 URL 无法解析") from exc
    if parsed.scheme.lower() not in {"http", "https"}:
        raise FetchError("只允许 http/https 来源，拒绝 file/javascript/data 等协议")
    if not parsed.hostname:
        raise FetchError("来源 URL 缺少主机名")
    if parsed.username is not None or parsed.password is not None:
        raise FetchError("来源 URL 不得携带用户名或密码")
    hostname = parsed.hostname.rstrip(".").casefold()
    if "%" in hostname or hostname == "localhost" or hostname.endswith((".localhost", ".local")):
        raise FetchError("来源不得指向本机或内网地址")
    addresses = _host_addresses(hostname)
    if not addresses or any(not _is_public_unicast(address) for address in addresses):
        raise FetchError("来源不得指向本机、内网、链路本地或保留地址")
    safe_url = urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path, parsed.query, ""))
    return safe_url, hostname, addresses


def validate_url(url: str) -> str:
    """Return a fragment-free URL, rejecting unsafe schemes and destinations."""
    return _validate_destination(url)[0]


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to a validated IP while verifying TLS for the URL hostname."""

    def __init__(self, hostname: str, address: str, port: int, timeout: float):
        super().__init__(address, port=port, timeout=timeout, context=ssl.create_default_context())
        self._pinned_server_hostname = hostname

    def connect(self) -> None:
        # self.host is the numeric, already validated address. Only SNI and
        # certificate hostname verification use the original DNS hostname.
        self.sock = socket.create_connection(
            (self.host, self.port), self.timeout, self.source_address,
        )
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=self._pinned_server_hostname,
        )


def _host_header(parsed, hostname: str) -> str:
    """Build Host from the URL authority, never from the pinned address."""
    original_hostname = parsed.hostname or hostname
    host = f"[{original_hostname}]" if ":" in original_hostname else original_hostname
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    return host


def _remaining_timeout(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FetchError("来源抓取超过总时限")
    return remaining


def _set_read_timeout(response, connection, deadline: float) -> None:
    """Apply the total budget to blocking reads, including slow body streams."""
    remaining = _remaining_timeout(deadline)
    sock = getattr(connection, "sock", None)
    if sock is None:
        raw = getattr(getattr(response, "fp", None), "raw", None)
        sock = getattr(raw, "_sock", None)
    if sock is not None:
        sock.settimeout(remaining)


def fetch_url(url: str, *, timeout: float = FETCH_TIMEOUT,
              max_bytes: int = MAX_RESPONSE_BYTES) -> dict:
    """Fetch public HTTP(S), pinning and revalidating every manual redirect."""
    if not 0 < timeout <= 30 or not 1 <= max_bytes <= MAX_RESPONSE_BYTES:
        raise FetchError("抓取超时或响应体积限制无效")
    started = time.monotonic()
    deadline = started + timeout
    current_url, hostname, addresses = _validate_destination(_clean_url(url))
    initial_url = current_url
    redirects = 0
    try:
        while True:
            parsed = urlsplit(current_url)
            scheme = parsed.scheme.lower()
            port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
            address = str(addresses[0])
            connection_timeout = _remaining_timeout(deadline)
            if scheme == "https":
                connection = _PinnedHTTPSConnection(hostname, address, port, connection_timeout)
            else:
                connection = http.client.HTTPConnection(address, port=port, timeout=connection_timeout)
            next_location = None
            try:
                target = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
                _remaining_timeout(deadline)
                connection.request("GET", target, headers={
                    "Host": _host_header(parsed, hostname),
                    "User-Agent": "amem-evidence/1.0",
                    "Accept": "text/plain, text/markdown, text/html, application/json",
                    "Accept-Encoding": "identity",
                })
                if connection.sock is not None:
                    connection.sock.settimeout(_remaining_timeout(deadline))
                response = connection.getresponse()
                try:
                    status = response.status
                    if status in {301, 302, 303, 307, 308}:
                        if redirects >= MAX_REDIRECTS:
                            raise FetchError("来源重定向超过 3 次上限")
                        next_location = response.headers.get("Location")
                        if not next_location:
                            raise FetchError("来源重定向缺少 Location")
                    else:
                        if not 200 <= status < 300:
                            retryable = status in {408, 425, 429} or 500 <= status <= 599
                            raise FetchError(f"来源返回 HTTP {status}", retryable=retryable)
                        length = response.headers.get("Content-Length")
                        if length:
                            try:
                                content_length = int(length)
                            except ValueError:
                                raise FetchError("响应 Content-Length 无效") from None
                            if content_length < 0:
                                raise FetchError("响应 Content-Length 无效")
                            if content_length > max_bytes:
                                raise FetchError(f"响应超过 {max_bytes} 字节上限")
                        chunks = []
                        response_bytes = 0
                        while True:
                            _set_read_timeout(response, connection, deadline)
                            chunk = response.read(min(65_536, max_bytes + 1 - response_bytes))
                            if not chunk:
                                break
                            chunks.append(chunk)
                            response_bytes += len(chunk)
                            if response_bytes > max_bytes:
                                raise FetchError(f"响应超过 {max_bytes} 字节上限")
                            _remaining_timeout(deadline)
                        raw = b"".join(chunks)
                        charset = response.headers.get_content_charset() or "utf-8"
                finally:
                    response.close()
            finally:
                connection.close()
            if next_location is not None:
                # http.client never follows redirects itself. Re-resolve and
                # validate every new destination before creating its connection.
                _remaining_timeout(deadline)
                current_url, hostname, addresses = _validate_destination(
                    _clean_url(urljoin(current_url, next_location))
                )
                redirects += 1
                continue
            final_url = current_url
            break
    except FetchError:
        raise
    except (http.client.HTTPException, TimeoutError, OSError) as exc:
        raise FetchError(f"来源连接或读取失败（{type(exc).__name__}）", retryable=True) from exc
    _remaining_timeout(deadline)
    try:
        text = raw.decode(charset, errors="replace")
    except LookupError:
        text = raw.decode("utf-8", errors="replace")
    # Redaction intentionally precedes hashing and every persistence step.
    safe_text = redact_text(text).strip()
    return {
        "url": initial_url,
        "final_url": final_url,
        "text": safe_text,
        "status_code": status,
        "response_bytes": response_bytes,
        "elapsed_seconds": time.monotonic() - started,
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def _query_candidates(query: str) -> list[dict]:
    candidates = []
    for index, match in enumerate(_URL_IN_TEXT.finditer(query), 1):
        url = _clean_url(match.group(0))
        candidates.append({
            "id": f"user:{index}", "kind": "url", "origin": "user_url",
            "location": url, "description": "本次提问中用户给出的 URL",
        })
    return candidates


def _docs_candidates(repo: Path, query: str, project: str) -> list[dict]:
    from amem.docs_index import search_docs

    try:
        entries = search_docs(query=query, project=project, limit=8, memory_repo=repo)["entries"]
    except (OSError, ValueError, TypeError) as exc:
        raise FetchError(f"无法读取 docs/INDEX.md（{type(exc).__name__}）") from exc
    candidates = []
    for entry_index, entry in enumerate(entries, 1):
        description = redact_text(str(entry.get("entry") or ""))[:1200]
        for url_index, match in enumerate(_HTTP_IN_TEXT.finditer(description), 1):
            candidates.append({
                "id": f"doc:{entry_index}:{url_index}", "kind": "url", "origin": "docs_index",
                "location": _clean_url(match.group(0)), "description": description,
            })
        note_path = entry.get("note_path")
        if isinstance(note_path, str) and note_path:
            try:
                path = Path(note_path).resolve(strict=True)
                relative = path.relative_to(repo.resolve()).as_posix()
            except (OSError, ValueError):
                continue
            if relative.startswith("docs/refs/") and path.suffix == ".md":
                candidates.append({
                    "id": f"docref:{entry_index}", "kind": "local", "origin": "docs_ref",
                    "location": str(path), "source": relative, "description": description,
                })
        local = re.search(r"路径：`([^`]+)`", description)
        if local:
            path = Path(local.group(1)).expanduser()
            candidates.append({
                "id": f"localdoc:{entry_index}", "kind": "local", "origin": "docs_index",
                "location": str(path), "source": f"local:{path}", "description": description,
            })
    return candidates


def _public_candidate(candidate: dict) -> dict:
    return {
        "id": candidate["id"], "kind": candidate["kind"], "origin": candidate["origin"],
        "location": redact_text(candidate["location"])[:1200],
        "description": candidate.get("description", "")[:1200],
    }


def _planner_completion(completion, query: str, candidates: list[dict], gap: str,
                        context: list[dict[str, str]]) -> list[dict]:
    reply = completion(
        '你是 amem 受控获取规划器。只允许从给定候选和受控工具中选择资料，不得生成事实或原文。'
        '返回 {"actions":[...]}，最多两个来源。候选必须用 {"tool":"select","id":"候选 id"} 选择；'
        '库内再次检索用 {"tool":"search","query":"短关键词","scope":"all"}；'
        '本地 Git 用 {"tool":"git","repo":"本地仓库","commit":"SHA","branch":"可选分支"}；'
        'Gitee PR 用 {"tool":"pr","pr_repo":"owner/repo","pr":"编号"}；'
        '番茄卡片用 {"tool":"card","card":"卡片 ID"}。profile 可省略。'
        '不得选择候选之外的 URL，不得返回 content 作为知识。来源不可得时返回空 actions 并在 gap 说明需要用户补充什么。',
        {
            "query": query, "knowledge_gap": gap, "recent_turns": context,
            "candidates": [_public_candidate(item) for item in candidates],
            "rules": {
                "max_sources": MAX_SOURCES, "no_arbitrary_web": True,
                "allowed": ["search", "registered docs/refs", "local Git", "Gitee PR", "Tomato card", "user URL"],
            },
        },
    )
    if not isinstance(reply, dict):
        raise ValueError("获取规划响应不是 JSON 对象")
    actions = reply.get("actions", reply.get("sources"))
    if not isinstance(actions, list):
        raise ValueError("获取规划响应缺少 actions 数组")
    return actions


def _action_tool(action: dict) -> str:
    return str(action.get("tool") or action.get("type") or "").strip().casefold()


def _selected_candidate(action: dict, candidates: list[dict]) -> dict | None:
    identifier = action.get("id") or action.get("source_id")
    if isinstance(identifier, str):
        return next((item for item in candidates if item["id"] == identifier), None)
    location = action.get("url") or action.get("location") or action.get("path")
    if not isinstance(location, str):
        return None
    clean = _clean_url(location)
    return next((item for item in candidates if item["location"] == clean
                 or redact_text(item["location"]) == clean), None)


def _live_candidate(action: dict, tool: str) -> dict:
    def text(name: str, maximum: int = 500) -> str:
        value = action.get(name, "")
        if not isinstance(value, str) or len(value) > maximum:
            raise FetchError(f"{tool} 来源的 {name} 参数无效")
        return value.strip()

    if tool == "git":
        repo, commit, branch = text("repo"), text("commit", 64), text("branch", 200)
        if not repo or not commit:
            raise FetchError("本地 Git 来源需要 repo 和 commit")
        return {"kind": tool, "origin": tool, "source": f"git:{repo}#{commit}",
                "request": {"repo": repo, "commit": commit, "branch": branch}}
    if tool == "pr":
        repo, number, profile = text("pr_repo", 300), text("pr", 30), text("profile", 100)
        if not repo or not number:
            raise FetchError("Gitee PR 来源需要 pr_repo 和 pr")
        return {"kind": tool, "origin": tool, "source": f"gitee:{repo}#{number}",
                "request": {"pr_repo": repo, "pr": number, "profile": profile}}
    card, profile = text("card", 100), text("profile", 100)
    if not card:
        raise FetchError("番茄卡片来源需要 card")
    return {"kind": "card", "origin": "tomato", "source": f"tomato:{card}",
            "request": {"card": card, "profile": profile}}


def _read_local(candidate: dict) -> dict:
    try:
        path = Path(candidate["location"]).resolve(strict=True)
        if not path.is_file():
            raise FetchError("登记文档不是可读取文件")
        with path.open("rb") as source:
            raw = source.read(MAX_RESPONSE_BYTES + 1)
    except FetchError:
        raise
    except OSError as exc:
        raise FetchError(f"登记文档读取失败（{type(exc).__name__}）") from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise FetchError(f"登记文档超过 {MAX_RESPONSE_BYTES} 字节上限")
    return {
        "text": redact_text(raw.decode("utf-8", errors="replace")).strip(),
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "final_url": candidate.get("source") or f"local:{path}",
    }


def _read_live(candidate: dict) -> dict:
    rows = collect_live(**candidate["request"])
    if len(rows) != 1 or not rows[0].get("ok"):
        detail = rows[0].get("error", "来源不可用") if rows else "来源未返回结果"
        raise FetchError(redact_text(str(detail)), retryable=True)
    row = rows[0]
    return {
        "text": json.dumps(row.get("data") or {}, ensure_ascii=False, sort_keys=True),
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "final_url": candidate["source"],
    }


def _obtain(candidate: dict) -> dict:
    if candidate["kind"] == "url":
        return fetch_url(candidate["location"])
    if candidate["kind"] == "local":
        return _read_local(candidate)
    return _read_live(candidate)


def _metadata(text: str, name: str) -> str:
    match = re.search(rf"(?m)^{re.escape(name)}: (.+)$", text)
    return match.group(1).strip() if match else ""


def _existing_saved(output: Path, source_uri: str, digest: str) -> dict | None:
    if not output.is_file():
        return None
    text = output.read_text(encoding="utf-8")
    try:
        saved_source = json.loads(_metadata(text, "source_url"))
        saved_final = json.loads(_metadata(text, "final_url"))
        fetched_at = json.loads(_metadata(text, "fetched_at"))
    except json.JSONDecodeError as exc:
        raise FetchError("已有获取记录的来源元数据无效") from exc
    if saved_source != redact_text(source_uri):
        raise FetchError("已有获取记录与当前 URL+sha256 不一致")
    if _metadata(text, "content_sha256") != digest or "\n---\n\n" not in text:
        raise FetchError("已有获取记录的内容摘要不一致")
    body = text.split("\n---\n\n", 1)[1].rstrip()
    if hashlib.sha256(body.encode("utf-8")).hexdigest() != digest:
        raise FetchError("已有获取记录原文校验失败")
    return {"fetched_at": fetched_at, "final_url": saved_final}


def _persist(repo: Path, project: str, candidate: dict, obtained: dict) -> dict:
    from amem.knowledge import ingest_file

    source_uri = candidate.get("source") or candidate["location"]
    final_uri = obtained.get("final_url") or source_uri
    safe_body = redact_text(obtained.get("text") or "").rstrip()
    if not safe_body.strip():
        raise FetchError("来源没有可保存的文本原文")
    digest = hashlib.sha256(safe_body.encode("utf-8")).hexdigest()
    identity = hashlib.sha256(source_uri.encode("utf-8")).hexdigest()[:20]
    staging = repo / ".amem" / "acquisition" / f"{identity}-{digest}.md"
    output = repo / "sessions" / "inputs" / (
        hashlib.sha256(str(staging.resolve()).encode()).hexdigest()[:16] + ".md"
    )
    existing = _existing_saved(output, source_uri, digest)
    if existing is not None:
        return {
            "source": redact_text(source_uri), "final_url": existing["final_url"],
            "path": str(output), "content_sha256": digest, "fetched_at": existing["fetched_at"],
            "state": "unchanged", "written": False, "remembered": False,
        }
    fetched_at = obtained["fetched_at"]
    document = "\n".join([
        "---",
        f"source_url: {json.dumps(redact_text(source_uri), ensure_ascii=False)}",
        f"final_url: {json.dumps(redact_text(final_uri), ensure_ascii=False)}",
        f"fetched_at: {json.dumps(fetched_at, ensure_ascii=False)}",
        f"content_sha256: {digest}",
        "---",
        "",
        safe_body,
        "",
    ])
    atomic_write_text(staging, document)
    try:
        ingested = ingest_file(staging, project, repo)
    except (OSError, ValueError, UnicodeError) as exc:
        raise FetchError(f"原文落库失败（{type(exc).__name__}）") from exc
    finally:
        try:
            staging.unlink()
        except OSError:
            pass
    if Path(ingested["path"]) != output:
        raise FetchError("原文落库路径校验失败")
    return {
        "source": redact_text(source_uri), "final_url": redact_text(final_uri),
        "path": str(output), "content_sha256": digest, "fetched_at": fetched_at,
        "state": ingested["state"], "written": True, "remembered": False,
    }


def _memory_state(repo: Path, relative: str) -> tuple[str, int]:
    database = repo / ".amem" / "knowledge.sqlite3"
    if not database.is_file():
        return "missing", 0
    connection = sqlite3.connect(str(database))
    try:
        row = connection.execute(
            "SELECT source.state, COUNT(fact.id) AS facts FROM source "
            "LEFT JOIN fact ON fact.path=source.path WHERE source.path=? GROUP BY source.state",
            (relative,),
        ).fetchone()
        return (str(row[0]), int(row[1])) if row else ("missing", 0)
    finally:
        connection.close()


def _refresh_memory(repo: Path, project: str, saved: list[dict], report: dict, completion) -> None:
    from amem.knowledge import distill

    for item in saved:
        try:
            relative = Path(item["path"]).resolve().relative_to(repo.resolve()).as_posix()
            state, facts = _memory_state(repo, relative)
            if state != "extracted":
                outcome = distill(
                    repo, 1, project_slug(project), include_details=True,
                    completion=completion, source_path=relative,
                )
                for error in outcome.get("errors", []):
                    message = error.get("error", "证据提炼失败") if isinstance(error, dict) else str(error)
                    report["errors"].append(redact_text(f"证据校验/提炼失败：{message}"))
                if outcome.get("mode") != "llm":
                    report["errors"].append("证据提炼未运行：模型未配置")
                state, facts = _memory_state(repo, relative)
            item["memory_state"] = state
            item["remembered"] = state == "extracted" and facts > 0
        except Exception as exc:  # Acquisition is best-effort; preserve the original QA result.
            report["errors"].append(redact_text(f"证据校验/提炼失败（{type(exc).__name__}）：{exc}"))
            item["memory_state"] = "error"
            item["remembered"] = False
        for source in report["sources"]:
            if source.get("source") == item["source"]:
                source["remembered"] = item["remembered"]
                source["memory_state"] = item.get("memory_state", "error")


def empty_report() -> dict:
    return {"attempted": False, "sources": [], "saved": [], "errors": [], "gap": None}


def _default_gap() -> str:
    return (
        "knowledge_gap：缺少可核验的受信原文。请提供本次问题相关的 URL、在 docs/INDEX.md 登记文档，"
        "或提供可查询的本地 Git commit、Gitee PR、番茄卡片。"
    )


def acquire(query: str, *, repo: Path, project: str = "", gap: str = "",
            context: list[dict[str, str]] | None = None, completion: Callable | None = None,
            search: Callable | None = None, evidence_sink: list[dict] | None = None) -> dict:
    """Plan and persist at most two allowed sources; never ingest model prose."""
    if completion is None:
        from amem.llm import complete_json as completion
    report = empty_report()
    report["attempted"] = True
    try:
        candidates = _query_candidates(query) + _docs_candidates(repo, query, project)
        actions = _planner_completion(completion, query, candidates, gap, context or [])
    except Exception as exc:  # Model/configuration errors must not break fallback QA.
        report["errors"].append(redact_text(f"主动获取规划失败（{type(exc).__name__}）：{exc}"))
        report["gap"] = _default_gap()
        return report

    useful_evidence = False
    for raw_action in actions[:MAX_SOURCES]:
        if not isinstance(raw_action, dict):
            report["errors"].append("获取操作无效：必须是对象")
            continue
        action = raw_action
        tool = _action_tool(action)
        if tool == "search":
            terms = action.get("query")
            scope = action.get("scope", "all")
            if not isinstance(terms, str) or not terms.strip() or not isinstance(scope, str):
                report["errors"].append("库内再次检索参数无效")
                continue
            terms = terms.strip()[:180]
            source = {"kind": "search", "source": f"库内检索：{redact_text(terms)}", "status": "empty"}
            report["sources"].append(source)
            try:
                if search is None:
                    from amem.knowledge import _search_evidence
                    rows = _search_evidence(repo, terms, project, 3, scope)
                else:
                    rows = search(terms, scope)
                if evidence_sink is not None:
                    evidence_sink.extend(rows)
                useful_evidence = bool(rows) or useful_evidence
                source["status"] = "found" if rows else "empty"
                source["evidence_count"] = len(rows)
            except Exception as exc:
                source["status"] = "error"
                report["errors"].append(redact_text(f"库内再次检索失败（{type(exc).__name__}）：{exc}"))
            continue

        candidate = None
        if tool in {"select", "url", "fetch", "document", "doc", "doc_ref", "local"}:
            candidate = _selected_candidate(action, candidates)
            if candidate is None:
                location = _clean_url(action.get("url") or action.get("location") or action.get("path")
                                      or action.get("id") or "未指定来源")
                safe_location = redact_text(location)[:500]
                report["sources"].append({"kind": "url", "source": safe_location, "status": "rejected"})
                report["errors"].append(f"来源不在白名单，已拒绝：{safe_location}")
                continue
        elif tool in {"git", "pr", "card"}:
            try:
                candidate = _live_candidate(action, tool)
            except FetchError as exc:
                report["errors"].append(redact_text(str(exc)))
                continue
        else:
            report["errors"].append(f"不支持的受控获取工具：{redact_text(tool or '空')}")
            continue

        source = {"kind": candidate["origin"], "source": redact_text(candidate.get("source") or candidate["location"]),
                  "status": "pending", "attempts": 0}
        report["sources"].append(source)
        last_error = None
        for attempt in range(MAX_RETRIES + 1):
            source["attempts"] = attempt + 1
            try:
                obtained = _obtain(candidate)
                item = _persist(repo, project, candidate, obtained)
                report["saved"].append(item)
                source["status"] = item["state"]
                source["path"] = item["path"]
                source["content_sha256"] = item["content_sha256"]
                last_error = None
                break
            except FetchError as exc:
                last_error = exc
                if not exc.retryable:
                    break
            except Exception as exc:  # Source adapters are isolated from QA fallback.
                last_error = FetchError(f"来源处理失败（{type(exc).__name__}）：{exc}")
                break
        if last_error is not None:
            source["status"] = "rejected" if "白名单" in str(last_error) else "error"
            report["errors"].append(redact_text(f"来源获取失败：{last_error}"))

    if report["saved"]:
        _refresh_memory(repo, project, report["saved"], report, completion)
    remembered = any(item["remembered"] for item in report["saved"])
    if remembered or useful_evidence:
        report["gap"] = None
    elif report["saved"]:
        report["gap"] = "knowledge_gap：原文已保存，但未形成通过原文引用校验的知识；请补充更完整资料。"
    else:
        report["gap"] = _default_gap()
    return report
