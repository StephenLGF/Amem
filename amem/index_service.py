"""End-to-end integration for evidence and Elasticsearch.

The independent modules own their schemas and transport.  This module owns the
caller's database lifecycle and, most importantly, treats Elasticsearch hits as
candidate identifiers only.  A hit is rendered exclusively from a current local
valid evidence document after project, tag and fingerprint checks.
"""

from __future__ import annotations

import hashlib
import importlib
import re
import sqlite3
from itertools import islice
from pathlib import Path
from typing import Any, Iterable

from amem import knowledge

_DOC_FIELDS = (
    "id", "path", "project", "summary", "tags", "quote", "dimension",
    "version", "fingerprint", "start", "end", "knowledge_id",
)
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_MAX_CANDIDATE_IDS = 100


def _module(name: str):
    return importlib.import_module(f"amem.{name}")


def _vault_alias(repo: Path) -> str:
    """Separate index lifecycles without including the local vault path on the wire."""
    identity = hashlib.sha256(str(repo.resolve()).encode("utf-8")).hexdigest()
    return "amem-vault-" + identity


def normalize_tags(tags: Any = ()) -> tuple[str, ...]:
    """Normalize repeated/comma-separated tags; every tag is an AND filter."""
    if tags is None:
        return ()
    if isinstance(tags, str):
        values: Iterable[Any] = (tags,)
    elif isinstance(tags, (list, tuple, set, frozenset)):
        values = tags
    else:
        raise ValueError("tags 必须是字符串或字符串数组")
    result: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError("每个标签都必须是字符串")
        for part in raw.split(","):
            value = part.strip().casefold()
            if not value:
                continue
            if len(value) > 100 or "\x00" in value or any(ch in value for ch in "\r\n"):
                raise ValueError("标签长度或内容无效")
            if value not in result:
                result.append(value)
    return tuple(result)


def _as_dict(document: Any) -> dict[str, Any] | None:
    if isinstance(document, dict):
        return document
    try:
        return {key: document[key] for key in document.keys()}
    except (AttributeError, IndexError, KeyError, TypeError):
        return None


def _document_identity(document: dict[str, Any]) -> tuple[str, str, str] | None:
    ident = document.get("id")
    path = document.get("path")
    fingerprint = document.get("fingerprint")
    if ident is None or not isinstance(path, str) or not isinstance(fingerprint, str):
        return None
    return str(ident), path, fingerprint


def _valid_documents(db: sqlite3.Connection, repo: Path, project: str = "", *,
                     document_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Materialize contract fields. Evidence verifies each distinct source once."""
    documents: list[dict[str, Any]] = []
    for raw in _module("evidence").documents(db, repo, document_ids=document_ids, project=project):
        item = _as_dict(raw)
        if item is None:
            continue
        item_project = item.get("project")
        if not isinstance(item_project, str) or (project and item_project != project):
            continue
        if not isinstance(item.get("path"), str) or not isinstance(item.get("summary"), str):
            continue
        if _document_identity(item) is None:
            continue
        document = {key: item.get(key) for key in _DOC_FIELDS}
        try:
            document["tags"] = list(normalize_tags(item.get("tags") or ()))
        except ValueError:
            document["tags"] = []
        documents.append(document)
    return documents


def _row(document: dict[str, Any], repo: Path, *, score: float, backend: str) -> dict[str, Any]:
    summary = " ".join(document["summary"].split())
    if len(summary) > 260:
        summary = summary[:259].rstrip() + "…"
    extra = {
        key: document.get(key)
        for key in ("dimension", "version", "fingerprint", "start", "end", "knowledge_id")
        if document.get(key) is not None
    }
    return {
        "source": document["path"], "path": str(repo / document["path"]),
        "entry": summary, "quote": document["quote"], "project": document["project"],
        "knowledge_tier": "formal", "tags": list(document["tags"]),
        "retrieval": backend, "score": score, **extra,
    }


def _local_tag_hits(documents: list[dict[str, Any]], repo: Path, query: str,
                    tags: tuple[str, ...], limit: int) -> list[dict[str, Any]]:
    """Offline/no-result fallback for tagged new-generation formal documents."""
    from amem.store import _formal_query, _formal_quote_score

    exact, concepts, identifiers = _formal_query(query)
    if query and not exact:
        return []
    found: dict[float, list[dict[str, Any]]] = {1.0: [], 0.95: []}
    for document in documents:
        if not set(tags).issubset(document["tags"]):
            continue
        score = _formal_quote_score(document["quote"], exact, concepts, identifiers) if exact else 1.0
        if score:
            found[score].append(_row(document, repo, score=score, backend="local_evidence"))
    return (found[1.0] + found[0.95])[:limit]


def search_formal(repo: Path | str, query: str, *, project: str = "",
                  tags: Any = (), limit: int = 15) -> list[dict[str, Any]]:
    """Return local-validated ES hits, or current local evidence on a miss.

    No remote exception escapes into the legacy query path.  If the second-
    generation evidence schema does not exist, the caller still has its old
    SQLite/Markdown fallback as well.
    """
    repo = Path(repo).resolve()
    query = str(query or "").strip()[:500]
    project = str(project or "").strip()
    wanted_tags = normalize_tags(tags)
    limit = max(0, int(limit))
    database = repo / ".amem" / "knowledge.sqlite3"
    if not limit or not database.is_file() or (not query and not wanted_tags):
        return []
    if query:
        from amem.store import _formal_query, _formal_quote_score

        exact, concepts, identifiers = _formal_query(query)
        if not exact:
            return []
        try:
            elastic = _module("elastic")
            if elastic.enabled():
                budget = min(_MAX_CANDIDATE_IDS, limit * 3)
                remote = elastic.search(query, project=project, tags=wanted_tags,
                                        limit=budget, identities_only=True, alias=_vault_alias(repo))
                ordered = {}
                for raw in islice(remote, budget):
                    candidate = _as_dict(raw)
                    identity = _document_identity(candidate) if candidate is not None else None
                    if (identity is not None and 0 < len(identity[0]) <= 256
                            and len(identity[1]) <= 1024 and _FINGERPRINT.fullmatch(identity[2])):
                        ordered[identity] = None
                if ordered:
                    with knowledge._read_index(repo) as db:
                        documents = _valid_documents(db, repo, project, document_ids=(
                            identity[0] for identity in ordered
                        ))
                    local = {_document_identity(item): item for item in documents}
                    accepted = []
                    for identity in ordered:
                        item = local.get(identity)
                        if item is None or not set(wanted_tags).issubset(item["tags"]):
                            continue
                        # ES also matches summaries/tags. A formal hit still needs
                        # the same local quote grounding as the offline scorer.
                        score = _formal_quote_score(item["quote"], exact, concepts, identifiers)
                        if score:
                            accepted.append(_row(item, repo, score=score, backend="elasticsearch"))
                            if len(accepted) >= limit:
                                break
                    if accepted:
                        return accepted
        except Exception:  # Optional transport/index failures never suppress local retrieval.
            pass
    try:
        with knowledge._read_index(repo) as db:
            documents = _valid_documents(db, repo, project)
    except (OSError, RuntimeError, ValueError, sqlite3.Error, ImportError):
        return []
    return _local_tag_hits(documents, repo, query, wanted_tags, limit)


def _prepare_documents(repo: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    with knowledge._index(repo) as db:
        evidence = _module("evidence")
        evidence.ensure(db)
        synced = evidence.sync(db, repo)
        documents = list(evidence.documents(db, repo))
    return synced if isinstance(synced, dict) else {"result": synced}, documents


def rebuild(repo: Path | str) -> dict[str, Any]:
    """Backfill local evidence and explicitly rebuild the optional remote index."""
    repo = Path(repo).resolve()
    synced, documents = _prepare_documents(repo)
    elastic = _module("elastic")
    enabled = bool(elastic.enabled())
    if enabled:
        elastic.rebuild(documents, alias=_vault_alias(repo))
    return {
        "operation": "rebuild", "enabled": enabled, "documents": len(documents),
        "evidence_sync": synced, "remote_updated": enabled,
    }


def sync(repo: Path | str) -> dict[str, Any]:
    """Backfill local evidence and explicitly synchronize the remote index."""
    repo = Path(repo).resolve()
    synced, documents = _prepare_documents(repo)
    elastic = _module("elastic")
    enabled = bool(elastic.enabled())
    if enabled:
        elastic.sync(documents, alias=_vault_alias(repo))
    return {
        "operation": "sync", "enabled": enabled, "documents": len(documents),
        "evidence_sync": synced, "remote_updated": enabled,
    }


def status(repo: Path | str) -> dict[str, Any]:
    """Report local valid document counts and dimensions."""
    repo = Path(repo).resolve()
    with knowledge._index(repo) as db:
        evidence = _module("evidence")
        evidence.ensure(db)
        documents = _valid_documents(db, repo)
    try:
        enabled = bool(_module("elastic").enabled())
    except Exception:  # noqa: BLE001 - a broken optional backend has a readable status
        enabled = False
    projects: dict[str, int] = {}
    dimensions: dict[str, int] = {}
    for document in documents:
        project = str(document.get("project") or "")
        dimension = str(document.get("dimension") or "")
        projects[project] = projects.get(project, 0) + 1
        dimensions[dimension] = dimensions.get(dimension, 0) + 1
    return {
        "enabled": enabled, "documents": len(documents), "projects": projects,
        "document_dimensions": dimensions,
    }
