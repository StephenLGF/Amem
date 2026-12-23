"""Small, dependency-free Elasticsearch 8 backend for AMem.

Only an explicitly configured loopback ``AMEM_ES_URL`` enables this module.
Documents contain metadata, summaries and short quotes; this module never reads
source files and rejects fields commonly used to accidentally submit full text.
All service failures are raised so callers can fall back to local retrieval.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import socket
import uuid
from collections.abc import Iterable
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote as urlquote
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

__all__ = [
    "ElasticConfigError",
    "ElasticDisabledError",
    "ElasticError",
    "enabled",
    "rebuild",
    "search",
    "sync",
]

_ALIAS = "amem-documents"
_TIMEOUT_SECONDS = 5.0
_BULK_BATCH = 250
_SCAN_BATCH = 500
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_DOCUMENT_FIELDS = (
    "id", "path", "project", "summary", "tags", "quote", "dimension",
    "version", "fingerprint", "start", "end", "knowledge_id", "source_day",
)
_FIELD_SET = frozenset(_DOCUMENT_FIELDS)
_STRING_FIELDS = frozenset({"path", "project", "summary", "quote", "dimension", "fingerprint", "source_day"})
_IDENTIFIER_FIELDS = frozenset({"version", "knowledge_id"})
_MAX_SUMMARY_CHARS = 600
_MAX_QUOTE_CHARS = 900


class ElasticError(RuntimeError):
    """The ES service failed or returned an unusable response."""


class _RejectRedirect(HTTPRedirectHandler):

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ElasticError("ES redirects are not allowed")


# An explicit loopback URL must not become a request to a non-loopback proxy or
# redirect target inherited from the process environment/server response.
_OPENER = build_opener(ProxyHandler({}), _RejectRedirect())


class ElasticConfigError(ElasticError, ValueError):
    """The configured URL is not an unambiguous loopback endpoint."""


class ElasticDisabledError(ElasticError):
    """An operation was attempted without AMEM_ES_URL."""


def _validate_base_url(raw: str) -> str:
    try:
        parts = urlsplit(raw)
        hostname = parts.hostname
        port = parts.port  # Also validates malformed and out-of-range ports.
        username = parts.username
        password = parts.password
    except ValueError as exc:
        raise ElasticConfigError("AMEM_ES_URL is invalid") from exc
    if parts.scheme not in {"http", "https"} or not hostname:
        raise ElasticConfigError("AMEM_ES_URL must use HTTP(S) on a loopback host")
    if username is not None or password is not None or parts.query or parts.fragment:
        raise ElasticConfigError("AMEM_ES_URL credentials, query and fragment are not allowed")
    normalized_host = hostname.rstrip(".").casefold()
    try:
        loopback = ipaddress.ip_address(normalized_host).is_loopback
    except ValueError:
        # Do not resolve arbitrary names: DNS answers can change after validation.
        loopback = normalized_host == "localhost"
    if not loopback:
        raise ElasticConfigError("AMEM_ES_URL must be loopback-only")
    # Assignment is only used to make malformed-port validation explicit.
    _ = port
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", "")).rstrip("/")


def _configured_url() -> str | None:
    raw = os.environ.get("AMEM_ES_URL", "").strip()
    return _validate_base_url(raw) if raw else None


def _configured_api_key() -> str:
    """Read the opt-in process credential, never interpolating it in errors."""
    value = os.environ.get("AMEM_ES_API_KEY", "")
    if value and (len(value) > 8192 or any(not 33 <= ord(char) <= 126 for char in value)):
        raise ElasticConfigError("AMEM_ES_API_KEY has invalid format")
    return value


def enabled() -> bool:
    """Return whether ES is configured; raise for a non-loopback/bad URL.

    Checking configuration never performs a network request. An empty setting is
    off by default, while a hostile or malformed non-empty setting is an error,
    not a silent fallback.
    """

    return _configured_url() is not None


def _prepare_documents(documents: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(documents, dict):
        raise TypeError("documents must be an iterable of dictionaries, not a dictionary")
    try:
        iterator = iter(documents)
    except TypeError as exc:
        raise TypeError("documents must be iterable") from exc
    prepared = []
    seen_ids = set()
    for position, document in enumerate(iterator):
        if not isinstance(document, dict):
            raise TypeError(f"document {position} is not a dictionary")
        unknown = set(document) - _FIELD_SET
        if unknown:
            names = ",".join(sorted(repr(key) for key in unknown))
            raise ValueError(f"document {position} has unsupported fields: {names}")
        if "id" not in document:
            raise ValueError(f"document {position} has no id")
        item = dict(document)
        ident = item["id"]
        if isinstance(ident, bool) or not isinstance(ident, (str, int)):
            raise TypeError(f"document {position} id must be a string or integer")
        if isinstance(ident, str) and not ident.strip():
            raise ValueError(f"document {position} id is empty")
        elastic_id = str(ident)
        if elastic_id in seen_ids:
            raise ValueError(f"duplicate document id at position {position}")
        seen_ids.add(elastic_id)
        for key in _STRING_FIELDS & item.keys():
            value = item[key]
            if value is not None and not isinstance(value, str):
                raise TypeError(f"document {position} {key} must be a string or null")
        # Bounds make the no-full-text guarantee structural rather than relying
        # on a caller merely naming a large transcript field ``quote``.
        if isinstance(item.get("summary"), str) and len(item["summary"]) > _MAX_SUMMARY_CHARS:
            raise ValueError(f"document {position} summary is too long")
        if isinstance(item.get("quote"), str) and len(item["quote"]) > _MAX_QUOTE_CHARS:
            raise ValueError(f"document {position} quote is too long")
        for key in _IDENTIFIER_FIELDS & item.keys():
            value = item[key]
            if value is not None and (isinstance(value, bool) or not isinstance(value, (str, int))):
                raise TypeError(f"document {position} {key} must be a string, integer or null")
        if "tags" in item:
            if not isinstance(item["tags"], list) or any(not isinstance(tag, str) for tag in item["tags"]):
                raise TypeError(f"document {position} tags must be a list of strings")
            item["tags"] = list(item["tags"])
        for key in ("start", "end"):
            value = item.get(key)
            if key in item and value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                raise TypeError(f"document {position} {key} must be an integer or null")
        prepared.append(item)
    return prepared


def _mapping() -> dict[str, Any]:
    keyword_text = {
        "type": "keyword",
        "fields": {"text": {"type": "text", "analyzer": "standard"}},
    }
    return {
        "settings": {"number_of_shards": 1, "number_of_replicas": 0},
        "mappings": {
            "dynamic": "strict",
            "properties": {
                "id": dict(keyword_text),
                "path": dict(keyword_text),
                "project": dict(keyword_text),
                "summary": {"type": "text", "analyzer": "standard"},
                "tags": {
                    "type": "text", "analyzer": "standard",
                    "fields": {"raw": {"type": "keyword", "ignore_above": 1024}},
                },
                "quote": {"type": "text", "analyzer": "standard"},
                "dimension": dict(keyword_text),
                "version": {"type": "keyword"},
                "fingerprint": {"type": "keyword"},
                "source_day": {"type": "keyword"},
                "start": {"type": "long"},
                "end": {"type": "long"},
                "knowledge_id": dict(keyword_text),
            },
        },
    }


def _response_hits(response: Any) -> list[dict[str, Any]]:
    try:
        hits = response["hits"]["hits"]
    except (KeyError, TypeError) as exc:
        raise ElasticError("ES response has no valid hits list") from exc
    if not isinstance(hits, list):
        raise ElasticError("ES response has no valid hits list")
    return hits


class _ElasticClient:

    def __init__(self, base_url: str, *, alias: str = _ALIAS):
        self.base_url = _validate_base_url(base_url)
        if not alias or any(character not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for character in alias):
            raise ValueError("index alias must contain only lowercase letters, digits, '_' and '-'")
        self.alias = alias

    def _auth_headers(self) -> dict[str, str]:
        return {}

    @staticmethod
    def _route(value: str) -> str:
        return urlquote(value, safe="")

    def _request(
        self, method: str, route: str, *, body: Any = None,
        query: dict[str, str] | None = None, allow_not_found: bool = False,
    ) -> Any:
        url = self.base_url + route
        if query:
            url += "?" + urlencode(query)
        data = None
        content_type = "application/json"
        if body is not None:
            if isinstance(body, bytes):
                data = body
                content_type = "application/x-ndjson"
            else:
                data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request = Request(url, data=data, method=method, headers={
            "Accept": "application/json",
            "Content-Type": content_type,
            "X-Elastic-Product": "Elasticsearch",
            **self._auth_headers(),
        })
        try:
            with _OPENER.open(request, timeout=_TIMEOUT_SECONDS) as response:
                payload = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(payload) > _MAX_RESPONSE_BYTES:
                    raise ElasticError("ES response is too large")
                status = response.status
        except HTTPError as exc:
            if allow_not_found and exc.code == 404:
                exc.close()
                return None
            code = exc.code
            exc.close()
            raise ElasticError(f"ES {method} {route} returned HTTP {code}") from None
        except ElasticError:
            raise
        except (URLError, socket.timeout, TimeoutError, OSError) as exc:
            raise ElasticError(f"ES {method} {route} failed: {exc.__class__.__name__}") from None
        if not 200 <= status < 300:
            raise ElasticError(f"ES {method} {route} returned HTTP {status}")
        if not payload:
            return {}
        try:
            return json.loads(payload.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ElasticError(f"ES {method} {route} returned invalid JSON") from exc

    def _alias_indices(self) -> list[str]:
        route = "/_alias/" + self._route(self.alias)
        response = self._request("GET", route, allow_not_found=True)
        if response is None:
            return []
        if not isinstance(response, dict):
            raise ElasticError("ES alias response is invalid")
        return list(response)

    def _current_index(self) -> str | None:
        indices = self._alias_indices()
        if not indices:
            return None
        if len(indices) != 1:
            raise ElasticError("ES document alias must resolve to exactly one index")
        return indices[0]

    def _new_index(self) -> str:
        return f"{self.alias}-{uuid.uuid4().hex}"

    def _bulk(self, index: str, operations: list[tuple[str, dict[str, Any]]]) -> None:
        route = f"/{self._route(index)}/_bulk"
        for offset in range(0, len(operations), _BULK_BATCH):
            batch = operations[offset:offset + _BULK_BATCH]
            lines = []
            for operation, document in batch:
                ident = str(document["id"])
                lines.append(json.dumps(
                    {operation: {"_index": index, "_id": ident}},
                    ensure_ascii=False, separators=(",", ":"),
                ))
                if operation != "delete":
                    lines.append(json.dumps(document, ensure_ascii=False, separators=(",", ":")))
            payload = ("\n".join(lines) + "\n").encode("utf-8")
            response = self._request("POST", route, body=payload)
            if not isinstance(response, dict) or not isinstance(response.get("items"), list):
                raise ElasticError("ES bulk response is invalid")
            if not isinstance(response.get("errors"), bool) or len(response["items"]) != len(batch):
                raise ElasticError("ES bulk response item count/status is invalid")
            for position, item in enumerate(response["items"]):
                if not isinstance(item, dict) or len(item) != 1:
                    raise ElasticError("ES bulk response item is invalid")
                result = next(iter(item.values()))
                if not isinstance(result, dict) or not isinstance(result.get("status"), int):
                    raise ElasticError("ES bulk response status is invalid")
                if not 200 <= result["status"] < 300:
                    raise ElasticError(f"ES bulk operation failed at batch item {position}")
            if response["errors"]:
                raise ElasticError("ES bulk operation failed")

    def _refresh(self, index: str) -> None:
        self._request("POST", f"/{self._route(index)}/_refresh")

    def rebuild(self, documents: Iterable[dict[str, Any]]) -> dict[str, Any]:
        """Build a fresh index, validate every bulk response, then swap the alias."""

        prepared = _prepare_documents(documents)
        old_indices = self._alias_indices()
        index = self._new_index()
        switched = False
        alias_attempted = False
        try:
            self._request("PUT", "/" + self._route(index), body=_mapping())
            self._bulk(index, [("index", document) for document in prepared])
            self._refresh(index)
            actions = [
                {"remove": {"index": old, "alias": self.alias}}
                for old in old_indices if old != index
            ]
            actions.append({"add": {"index": index, "alias": self.alias}})
            alias_attempted = True
            self._request("POST", "/_aliases", body={"actions": actions})
            switched = True
        except Exception:
            alias_checked = False
            if not switched and alias_attempted:
                try:
                    switched = index in self._alias_indices()
                    alias_checked = True
                except ElasticError:
                    # An unknown alias result must never lead to deleting the
                    # possibly-live new index. It may be left for later cleanup.
                    pass
            if not switched and (not alias_attempted or alias_checked):
                try:
                    self._request("DELETE", "/" + self._route(index))
                except ElasticError:
                    pass
            if not switched:
                raise
        for old in old_indices:
            if old != index:
                try:
                    self._request("DELETE", "/" + self._route(old))
                except ElasticError:
                    # Retirement is best-effort after the atomic switch: failing
                    # the operation now would falsely imply the old index is live.
                    pass
        return {
            "index": index, "count": len(prepared), "indexed": len(prepared),
            "deleted": 0, "unchanged": 0,
        }

    def _remote_documents(self, index: str) -> dict[str, dict[str, Any]]:
        response = self._request(
            "POST", f"/{self._route(index)}/_search",
            query={"scroll": "1m"},
            body={
                "size": _SCAN_BATCH, "_source": list(_DOCUMENT_FIELDS),
                "query": {"match_all": {}}, "sort": ["_doc"],
            },
        )
        documents: dict[str, dict[str, Any]] = {}
        scroll_id = None
        seen_pages = set()
        try:
            while True:
                if not isinstance(response, dict):
                    raise ElasticError("ES scroll response is invalid")
                scroll_id = response.get("_scroll_id", scroll_id)
                hits = _response_hits(response)
                page_ids = []
                for hit in hits:
                    if not isinstance(hit, dict) or not isinstance(hit.get("_id"), str):
                        raise ElasticError("ES scan hit has no valid id")
                    source = hit.get("_source", {})
                    if not isinstance(source, dict):
                        raise ElasticError("ES scan hit has no valid source")
                    page_ids.append(hit["_id"])
                    documents[hit["_id"]] = {key: value for key, value in source.items() if key in _FIELD_SET}
                if len(hits) < _SCAN_BATCH:
                    break
                # A broken scroll that repeats a full page must fail, not turn a
                # synchronization retry into an infinite sequence of requests.
                page_signature = tuple(page_ids)
                if page_signature in seen_pages:
                    raise ElasticError("ES scroll made no forward progress")
                seen_pages.add(page_signature)
                if not scroll_id:
                    raise ElasticError("ES scan response has no scroll id")
                response = self._request(
                    "POST", "/_search/scroll",
                    body={"scroll": "1m", "scroll_id": scroll_id},
                )
        finally:
            if scroll_id:
                try:
                    self._request("DELETE", "/_search/scroll", body={"scroll_id": [scroll_id]})
                except ElasticError:
                    pass
        return documents

    def upsert(self, documents: Iterable[dict[str, Any]], *, delete_ids: Iterable[str] = ()) -> None:
        if len(self._alias_indices()) != 1:
            raise ElasticError("ES alias is not provisioned; run index sync first")
        prepared = _prepare_documents(documents)
        operations: list[tuple[str, dict[str, Any]]] = [("index", item) for item in prepared]
        for key in sorted(set(str(item) for item in delete_ids if item)):
            operations.append(("delete", {"id": key}))
        if operations:
            self._bulk(self.alias, operations)
            self._refresh(self.alias)

    def sync(self, documents: Iterable[dict[str, Any]]) -> dict[str, Any]:
        """Reconcile desired documents, including removals; retry safely later."""

        prepared = _prepare_documents(documents)
        index = self._current_index()
        if index is None:
            return self.rebuild(prepared)
        remote = self._remote_documents(index)
        desired = {str(document["id"]): document for document in prepared}
        operations = [
            ("index", document)
            for key, document in desired.items()
            if remote.get(key) != document
        ]
        indexed = len(operations)
        deleted = 0
        for key in sorted(set(remote) - set(desired)):
            # Bulk delete needs only the stable id; never echo retained excerpts.
            operations.append(("delete", {"id": key}))
            deleted += 1
        self._bulk(index, operations)
        # Refresh even a no-op retry: the previous request may have written its
        # bulk items successfully and failed only while refreshing visibility.
        self._refresh(index)
        return {
            "index": index, "count": len(prepared), "indexed": indexed,
            "deleted": deleted, "unchanged": len(prepared) - indexed,
        }

    def search(
        self, query: str, *, project: str = "", tags: Iterable[str] = (), limit: int = 15,
        identities_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Search excerpts/metadata with exact project and ANDed tag filters."""

        if not isinstance(query, str):
            raise TypeError("query must be a string")
        if not isinstance(project, str):
            raise TypeError("project must be a string")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 <= limit <= 10000:
            raise ValueError("limit must be an integer between 0 and 10000")
        if isinstance(tags, str):
            wanted_tags = [tags]
        else:
            try:
                wanted_tags = list(tags)
            except TypeError as exc:
                raise TypeError("tags must be iterable") from exc
        if any(not isinstance(tag, str) or not tag for tag in wanted_tags):
            raise ValueError("tags must contain non-empty strings")
        if not limit:
            return []

        filters = []
        if project:
            filters.append({"term": {"project": project}})
        # One exact term clause per tag gives AND, rather than a terms() OR.
        filters.extend({"term": {"tags.raw": tag}} for tag in wanted_tags)
        text = query.strip()
        if text:
            should = [
                {"match_phrase": {"summary": {"query": text, "boost": 4.0}}},
                {"match_phrase": {"quote": {"query": text, "boost": 2.0}}},
                {"term": {"id": {"value": text, "boost": 10.0}}},
                {"term": {"path": {"value": text, "boost": 3.0}}},
                {"term": {"fingerprint": {"value": text, "boost": 3.0}}},
                {"term": {"version": {"value": text, "boost": 2.0}}},
            ]
            clause = {
                "multi_match": {
                    "query": text, "type": "best_fields", "operator": "and",
                    "fields": [
                        "summary^5", "quote^3", "path.text^2", "project.text^2",
                        "tags^2", "id.text^2", "dimension.text", "knowledge_id.text",
                        "version",
                    ],
                },
            }
            query_body: dict[str, Any] = {
                "bool": {"must": [clause], "should": should, "filter": filters},
            }
        else:
            query_body = {"bool": {"must": [{"match_all": {}}], "filter": filters}}
        source_fields = ("id", "path", "fingerprint") if identities_only else _DOCUMENT_FIELDS
        response = self._request(
            "POST", f"/{self._route(self.alias)}/_search",
            body={"size": limit, "_source": list(source_fields), "query": query_body},
        )
        results = []
        for hit in _response_hits(response):
            if not isinstance(hit, dict) or not isinstance(hit.get("_source"), dict):
                raise ElasticError("ES search hit has no valid source")
            source = hit["_source"]
            results.append({key: value for key, value in source.items() if key in source_fields})
        return results


    def search_ranked(self, query: str, *, project: str = "", tags: Iterable[str] = (),
                      source_day: str = "", limit: int = 15) -> list[dict[str, Any]]:
        """Retrieve independent field tiers in one HTTP request using native ES scores."""
        text = query.casefold().strip("。！？!? \t\n")
        words = tuple(dict.fromkeys(text.split()))
        if not words or not 1 <= limit <= 100:
            return []
        filters = [{"term": {"tags.raw": tag}} for tag in tags]
        if project:
            filters.append({"term": {"project": project}})
        if source_day:
            filters.append({"term": {"source_day": source_day}})
        keyword_clauses = [{"term": {"tags.raw": text}}]
        if len(words) > 1:
            keyword_clauses.append({"bool": {"must": [{"term": {"tags.raw": w}} for w in words]}})
        clauses = [("keyword", {"dis_max": {"queries": keyword_clauses}})]
        for field, tier in (("summary", "summary"), ("quote", "fragment")):
            clauses.append((tier, {"bool": {
                "must": [{"match": {field: {"query": text, "operator": "and"}}}],
                "should": [{"match_phrase": {field: {"query": text, "boost": 2.0}}}],
            }}))
        lines = []
        for _, clause in clauses:
            lines.extend(({}, {"size": limit, "track_total_hits": False, "_source": list(_DOCUMENT_FIELDS),
                               "query": {"bool": {"must": [clause], "filter": filters}}}))
        payload = ("\n".join(json.dumps(line, ensure_ascii=False, separators=(",", ":"))
                             for line in lines) + "\n").encode("utf-8")
        response = self._request("POST", f"/{self._route(self.alias)}/_msearch", body=payload)
        batches = response.get("responses") if isinstance(response, dict) else None
        if not isinstance(batches, list) or len(batches) != len(clauses):
            raise ElasticError("ES ranked search returned an invalid response")
        rows = []
        for (tier, _), batch in zip(clauses, batches):
            if not isinstance(batch, dict) or batch.get("error") or batch.get("timed_out"):
                raise ElasticError("ES ranked search did not finish all tiers")
            for hit in _response_hits(batch)[:limit]:
                if not isinstance(hit, dict) or not isinstance(hit.get("_source"), dict):
                    raise ElasticError("ES ranked search returned an invalid document")
                score = hit.get("_score")
                if type(score) not in (int, float) or not math.isfinite(score) or score < 0:
                    raise ElasticError("ES ranked search returned an invalid score")
                item = {key: value for key, value in hit["_source"].items() if key in _FIELD_SET}
                rows.append({**item, "match_field": tier, "es_score": score})
        return rows


def _client(*, alias: str = _ALIAS) -> _ElasticClient:
    base_url = _configured_url()
    if base_url is None:
        raise ElasticDisabledError("AMEM_ES_URL is not configured")
    api_key = _configured_api_key()
    if not api_key:
        return _ElasticClient(base_url, alias=alias)

    class _AuthenticatedElasticClient(_ElasticClient):
        def _auth_headers(self) -> dict[str, str]:
            return {"Authorization": "ApiKey " + api_key}

    return _AuthenticatedElasticClient(base_url, alias=alias)


def rebuild(documents: Iterable[dict[str, Any]], *, alias: str = _ALIAS) -> dict[str, Any]:
    """Atomically replace the enabled backend with the supplied documents."""

    return _client(alias=alias).rebuild(documents)


def sync(documents: Iterable[dict[str, Any]], *, alias: str = _ALIAS) -> dict[str, Any]:
    """Incrementally apply updates and stale-id deletions to the enabled backend."""

    return _client(alias=alias).sync(documents)


def upsert(documents: Iterable[dict[str, Any]], *, alias: str = _ALIAS,
           delete_ids: Iterable[str] = ()) -> None:
    """Append verified fragments and optionally retire superseded IDs on a provisioned alias."""
    _client(alias=alias).upsert(documents, delete_ids=delete_ids)


def search(query: str, *, project: str = "", tags: Iterable[str] = (), limit: int = 15,
           identities_only: bool = False, alias: str = _ALIAS) -> list[dict[str, Any]]:
    """Return source document dictionaries; never suppress a service failure."""

    return _client(alias=alias).search(query, project=project, tags=tags, limit=limit, identities_only=identities_only)



def search_ranked(query: str, *, project: str = "", tags: Iterable[str] = (),
                  source_day: str = "", limit: int = 15, alias: str = _ALIAS) -> list[dict[str, Any]]:
    return _client(alias=alias).search_ranked(query, project=project, tags=tags,
                                            source_day=source_day, limit=limit)
