"""End-to-end integration for evidence and Elasticsearch.

The independent modules own their schemas and transport.  This module owns the
caller's database lifecycle and, most importantly, treats Elasticsearch hits as
candidate identifiers only.  A hit is rendered exclusively from a current local
valid evidence document after project, tag and fingerprint checks.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import sqlite3
from datetime import date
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
_MATCH_RANK = {'keyword': 3, 'summary': 2, 'fragment': 1}
_CERT_BONUS = 0.05


def _module(name: str):
    return importlib.import_module(f"amem.{name}")


def _elastic_for_repo(repo: Path):
    return _module("local_es").for_repo(repo, _module("elastic"))


def _vault_alias(repo: Path) -> str:
    """Separate index lifecycles without including the local vault path on the wire."""
    identity = hashlib.sha256(str(repo.resolve()).encode("utf-8")).hexdigest()
    return "amem-fragment-v2-" + identity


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


def index_project(value):
    """Normalize temporary worktree names only in the search projection."""
    if not value or value == "openclaw-couldn-t-finish-this-request" or re.fullmatch(
            r"(?=[a-f0-9]*[0-9])[a-f0-9]{8}|h[0-9]{3}(?:-h[0-9]{3})*", value, re.I):
        return "unclassified"
    return value


def _candidate_documents(db, repo, *, document_ids=None, project="", paths=()):
    """Verified excerpts awaiting certification are ordinary searchable evidence."""
    if not _module("evidence")._has_table(db, "prepared_candidate"):
        return
    evidence = _module("evidence")
    clauses = ["c.origin='distill'", "c.status IN ('awaiting_exam','promoted')",
               "s.state IN ('awaiting_exam','extracted')"]
    args = []
    if project:
        clauses.append("c.project=?")
        args.append(project)
    if document_ids is not None:
        if not document_ids:
            return
        clauses.append("c.id IN (" + ",".join("?" for _ in document_ids) + ")")
        args.extend(document_ids)
    if paths:
        clauses.append("c.source_path IN (" + ",".join("?" for _ in paths) + ")")
        args.extend(paths)
    if evidence._has_table(db, "fact"):
        clauses.append("""NOT EXISTS (SELECT 1 FROM fact f WHERE f.path=c.source_path
                           AND f.evidence=c.evidence AND s.state='extracted')""")
    isolation = evidence._isolation_context(db, repo)
    files = {}
    seen = set()
    for identifier, path, fp, group, summary, keywords, quote in db.execute(
        """SELECT c.id,c.source_path,c.fingerprint,c.project,c.summary,c.keywords,c.evidence
           FROM prepared_candidate c JOIN source s ON s.path=c.source_path
             AND s.fingerprint=c.fingerprint AND s.project=c.project WHERE """ +
        " AND ".join(clauses) + " ORDER BY c.id", args
    ):
        if not isinstance(summary, str) or not 0 < len(summary) <= 600 or not isinstance(quote, str) or not 0 < len(quote) <= 900:
            continue
        if evidence._isolated(repo, path, fp, isolation):
            continue
        key = path, fp
        if key not in files:
            files[key] = evidence._read_source(repo, path, fp)
        source = files[key]
        located = evidence._locate(source[1], quote) if source else None
        if located is None or located[0] != quote or len(quote.strip()) >= len(source[1].strip()):
            continue
        identity = (path, fp, group, quote)
        if identity in seen:
            continue
        seen.add(identity)
        yield {"id": identifier, "path": path, "project": index_project(group), "summary": summary,
               "tags": evidence._legacy_keywords(keywords) or [], "quote": quote, "dimension": "distill",
               "version": fp, "fingerprint": fp, "start": located[1], "end": located[2],
               "knowledge_id": identifier}


def _unified_documents(db, repo, *, document_ids=None, project=""):
    evidence = _module("evidence")
    # Preserve published document identities; do not add the same excerpt twice.
    raw_project = "" if project == "unclassified" else project
    current = [dict(row, project=index_project(row["project"]))
               for row in evidence.documents(db, repo, document_ids=document_ids, project=raw_project)]
    occupied = {(x["project"], x["path"], x["fingerprint"], x["quote"]) for x in current}
    yield from current
    for item in _candidate_documents(db, repo, document_ids=document_ids, project=raw_project):
        key = (item["project"], item["path"], item["fingerprint"], item["quote"])
        if key not in occupied:
            occupied.add(key)
            yield item


def _valid_documents(db: sqlite3.Connection, repo: Path, project: str = "", *,
                     document_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Materialize contract fields. Evidence verifies each distinct source once."""
    documents: list[dict[str, Any]] = []
    for raw in _unified_documents(db, repo, document_ids=document_ids, project=project):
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
        **({"source_day": document["source_day"]} if "source_day" in document else {}),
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
    # Prefer independent sources within a relevance band, retaining all excerpts.
    result = []
    for band in found.values():
        seen = set()
        repeats = []
        for hit in band:
            (repeats if hit["source"] in seen else result).append(hit)
            seen.add(hit["source"])
        result.extend(repeats)
    return result[:limit]


_ES_FIELDS = (*_DOC_FIELDS, "source_day")


def _fragment_sha(document: dict[str, Any]) -> str:
    payload = {key: document.get(key) for key in _ES_FIELDS}
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _seal_fragments(db: sqlite3.Connection, documents: list[dict[str, Any]]) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS es_fragment_manifest (
        document_id TEXT PRIMARY KEY, fragment_sha TEXT NOT NULL
    )""")
    db.execute("DELETE FROM es_fragment_manifest")
    db.executemany("INSERT INTO es_fragment_manifest VALUES (?,?)",
                   ((str(item["id"]), _fragment_sha(item)) for item in documents))


def _sealed_fragments(db: sqlite3.Connection, repo: Path, identifiers: tuple[str, ...]) -> dict:
    if not identifiers or len(identifiers) > 3 * _MAX_CANDIDATE_IDS:
        return {}
    placeholders = ",".join("?" for _ in identifiers)
    isolation = ""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_batch_disposition'").fetchone():
        isolation = """AND NOT EXISTS (SELECT 1 FROM manual_batch_disposition q
          WHERE q.path=s.path AND q.fingerprint=s.fingerprint
          AND q.applied_state='review_quarantined')"""
    sql = f"""SELECT m.document_id,m.fragment_sha,s.path,s.fingerprint,s.project,s.source_day
              FROM es_fragment_manifest m
              JOIN knowledge_evidence d ON d.document_id=m.document_id
              JOIN knowledge_version v ON v.id=d.version_id AND v.state='active'
              JOIN knowledge k ON k.knowledge_id=v.knowledge_id
              JOIN evidence e ON e.id=d.evidence_id
              JOIN source s ON s.path=e.path AND s.fingerprint=e.fingerprint
                AND s.project=v.project AND s.state='extracted'
              LEFT JOIN legacy_fact_state l ON l.version_id=v.id AND l.knowledge_id=k.knowledge_id
              LEFT JOIN fact f ON f.id=l.fact_id
              WHERE m.document_id IN ({placeholders})
              AND (k.origin='published' OR (k.origin='legacy' AND k.current_version_id=v.id
                   AND l.state='active' AND f.path=s.path))
              AND NOT EXISTS (SELECT 1 FROM evaluation_skip x
                WHERE x.path=s.path AND x.fingerprint=s.fingerprint)
              {isolation}"""
    sealed = {row[0]: (*row[1:4], index_project(row[4]), row[5]) for row in db.execute(sql, identifiers)}
    pending = tuple(i for i in identifiers if i not in sealed)
    if pending:
        manifest = dict(db.execute("SELECT document_id,fragment_sha FROM es_fragment_manifest WHERE document_id IN (" +
                                   ",".join("?" for _ in pending) + ")", pending))
        for item in _candidate_documents(db, repo, document_ids=tuple(manifest)):
            day = db.execute("SELECT source_day FROM source WHERE path=?", (item["path"],)).fetchone()[0]
            item["source_day"] = day
            if _fragment_sha(item) == manifest[item["id"]]:
                sealed[item["id"]] = (manifest[item["id"]], item["path"], item["fingerprint"], item["project"], day)
    return sealed


def search_indexed(repo: Path | str, query: str, *, project: str = "",
                   tags: Any = (), source_day: str = "", limit: int = 15) -> list[dict[str, Any]]:
    """Retrieve sealed excerpts only; never read local Markdown or SQLite quote bodies."""
    from amem.store import _formal_query, _formal_quote_score
    repo = Path(repo).resolve()
    wanted_tags = normalize_tags(tags)
    limit = max(0, int(limit))
    exact, concepts, identifiers = _formal_query(query)
    if not exact or not limit or not (repo / ".amem" / "knowledge.sqlite3").is_file():
        return []
    try:
        elastic = _elastic_for_repo(repo)
        if not elastic.enabled():
            return []
        budget = min(_MAX_CANDIDATE_IDS, limit * 3)
        remote = elastic.search(query, project=project, tags=wanted_tags,
                                limit=budget, alias=_vault_alias(repo))
        candidates = []
        for raw in islice(remote, budget):
            item = _as_dict(raw)
            identity = _document_identity(item) if item is not None else None
            if (identity is not None and 0 < len(identity[0]) <= 256
                    and len(identity[1]) <= 1024 and _FINGERPRINT.fullmatch(identity[2])
                    and isinstance(item.get("quote"), str) and 0 < len(item["quote"]) <= 900
                    and isinstance(item.get("summary"), str) and len(item["summary"]) <= 600):
                candidates.append((identity, item))
        with knowledge._read_index(repo) as db:
            sealed = _sealed_fragments(db, repo, tuple(dict.fromkeys(identity[0] for identity, _ in candidates)))
            certified = _exam_certified_docs(db, tuple(sealed))
        rules = knowledge._evaluation_rules(repo) if knowledge._evaluation_isolation_enabled() else {}
        result = []
        seen = set()
        for (identifier, path, fingerprint), item in candidates:
            if identifier in seen or identifier not in sealed:
                continue
            digest, current_path, current_fingerprint, current_project, current_day = sealed[identifier]
            if ((path, fingerprint, item.get("project"), item.get("source_day")) !=
                    (current_path, current_fingerprint, current_project, current_day)
                    or project and current_project != project or source_day and current_day != source_day
                    or digest != _fragment_sha(item)
                    or knowledge._matched_evaluation_rule(repo, path, rules) is not None):
                continue
            normalized = normalize_tags(item.get("tags") or ())
            if not set(wanted_tags).issubset(normalized):
                continue
            score = _formal_quote_score(item["quote"], exact, concepts, identifiers)
            if score:
                seen.add(identifier)
                result.append(_row(item, repo, score=score, backend="elasticsearch") | {"certified": identifier in certified})
                if len(result) >= limit:
                    break
        return result
    except Exception:  # Unsupported, unavailable and unsealed indexes all fall back locally.
        return []


def normalize_source_day(value: str) -> str:
    if value == "":
        return value
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        raise ValueError("日期必须为 YYYY-MM-DD")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ValueError("日期必须是有效日期（YYYY-MM-DD）") from None


def _matches_field(document, tier, exact, concepts, identifiers) -> bool:
    from amem.store import _formal_quote_score

    if tier == "keyword":
        tags = set(normalize_tags(document.get("tags") or ()))
        if " ".join(exact) in tags or set(exact).issubset(tags):
            return True
        if tags:
            tag_blob = " ".join(sorted(tags))
            if _formal_quote_score(tag_blob, exact, concepts, identifiers):
                return True
            if concepts and all(any(c in tag for tag in tags) for c in concepts):
                if not identifiers or all(any(i in tag for tag in tags) for i in identifiers):
                    return True
        return False
    field = {"summary": "summary", "fragment": "quote"}.get(tier)
    return bool(field and _formal_quote_score(document[field], exact, concepts, identifiers))


def _exam_certified_docs(db: sqlite3.Connection, identifiers: tuple[str, ...]) -> set[str]:
    """Only a valid version-bound receipt can provide a boost. No Markdown reads."""
    if not identifiers or not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='evolution_review'",
    ).fetchone():
        return set()
    from amem.evolution import bonus
    marks = ",".join("?" for _ in identifiers)
    rows = db.execute(f"""SELECT d.document_id,c.id AS candidate_id,c.project
                          FROM knowledge_evidence d JOIN evidence e ON e.id=d.evidence_id
                          JOIN knowledge_version v ON v.id=d.version_id
                          JOIN legacy_fact_state l ON l.version_id=d.version_id AND l.state='active'
                          JOIN fact f ON f.id=l.fact_id
                          JOIN prepared_candidate c ON c.source_path=e.path AND c.fingerprint=e.fingerprint
                             AND c.project=v.project AND c.summary=f.summary
                             AND c.evidence=f.evidence
                          WHERE d.document_id IN ({marks})""", identifiers)
    certified = {r["document_id"] for r in rows if bonus(db,r["project"],r["candidate_id"])}
    for identifier, project in db.execute(f"SELECT id,project FROM prepared_candidate WHERE id IN ({marks})", identifiers):
        if bonus(db, project, identifier):
            certified.add(identifier)
    return certified


def search_ranked_index(repo: Path | str, query: str, *, project: str = "",
                        tags: Any = (), source_day: str = "", limit: int = 15) -> list[dict[str, Any]]:
    """Fast Agent search: match by tier; order by relevance within that tier."""
    from amem.store import _formal_query

    repo = Path(repo).resolve()
    wanted_tags = normalize_tags(tags)
    source_day = normalize_source_day(source_day)
    limit = max(0, int(limit))
    exact, concepts, identifiers = _formal_query(query)
    if not exact or not limit or not (repo / ".amem" / "knowledge.sqlite3").is_file():
        return []
    try:
        backend = _elastic_for_repo(repo)
        if not backend.enabled():
            return []
        budget = min(_MAX_CANDIDATE_IDS, limit * 3)
        remote = backend.search_ranked(query, alias=_vault_alias(repo), project=project,
                                       source_day=source_day, tags=wanted_tags, limit=budget)
        candidates = []
        for raw in islice(remote, 3 * budget):
            item = _as_dict(raw)
            identity = _document_identity(item) if item is not None else None
            if (identity is not None and 0 < len(identity[0]) <= 256 and len(identity[1]) <= 1024
                    and _FINGERPRINT.fullmatch(identity[2])
                    and isinstance(item.get("quote"), str) and 0 < len(item["quote"]) <= 900
                    and isinstance(item.get("summary"), str) and len(item["summary"]) <= 600):
                candidates.append((identity, item))
        keys = tuple(dict.fromkeys(identity[0] for identity, _ in candidates))
        with knowledge._read_index(repo) as db:
            db.execute("BEGIN")
            sealed = _sealed_fragments(db, repo, keys)
            certified = _exam_certified_docs(db, tuple(sealed))
        rules = knowledge._evaluation_rules(repo) if knowledge._evaluation_isolation_enabled() else {}
        best = {}
        for (identifier, path, fingerprint), item in candidates:
            if identifier not in sealed:
                continue
            digest, current_path, current_fingerprint, current_project, current_day = sealed[identifier]
            if ((path, fingerprint, item.get("project"), item.get("source_day")) !=
                    (current_path, current_fingerprint, current_project, current_day)
                    or project and current_project != project or source_day and current_day != source_day
                    or digest != _fragment_sha(item)
                    or knowledge._matched_evaluation_rule(repo, path, rules) is not None
                    or not set(wanted_tags).issubset(normalize_tags(item.get("tags") or ()))):
                continue
            tier = item["match_field"]
            if not _matches_field(item, tier, exact, concepts, identifiers):
                continue
            score = float(item["es_score"]) + (_CERT_BONUS if identifier in certified else 0.0)
            order = (_MATCH_RANK[tier], score)
            if identifier not in best or order > best[identifier][0]:
                best[identifier] = (order, _row(item, repo, score=score, backend="elasticsearch") | {
                    "match_field": tier, "es_score": item["es_score"], "certified": identifier in certified,
                })
        ordered = sorted(best.items(), key=lambda pair: (-pair[1][0][0], -pair[1][0][1], pair[0]))
        return [value[1] for _, value in ordered[:limit]]
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, sqlite3.Error):
        return []


def search_ranked_local(repo: Path | str, query: str, *, project: str = "",
                        tags: Any = (), source_day: str = "", limit: int = 15) -> list[dict[str, Any]]:
    """On an ES miss, use the same tier order over locally verified documents."""
    from amem.store import _formal_query

    repo = Path(repo).resolve()
    wanted_tags = set(normalize_tags(tags))
    source_day = normalize_source_day(source_day)
    exact, concepts, identifiers = _formal_query(query)
    if limit <= 0 or not (exact or wanted_tags) or not (repo / ".amem" / "knowledge.sqlite3").is_file():
        return []
    try:
        with knowledge._read_index(repo) as db:
            db.execute("BEGIN")
            dates = dict(db.execute("SELECT path,source_day FROM source"))
            documents = [item for item in _valid_documents(db, repo, project)
                         if (not source_day or dates.get(item["path"]) == source_day)
                         and wanted_tags.issubset(item["tags"])]
            matches = {}
            for item in documents:
                tier = next((tier for tier in _MATCH_RANK
                             if exact and _matches_field(item, tier, exact, concepts, identifiers)), "")
                if tier or not exact:
                    matches[str(item["id"])] = (tier, item)
            match_keys = list(matches)
            certified = set()
            for offset in range(0, len(match_keys), _MAX_CANDIDATE_IDS):
                certified.update(_exam_certified_docs(db, tuple(match_keys[offset:offset + _MAX_CANDIDATE_IDS])))
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, sqlite3.Error):
        return []
    ordered = sorted(matches, key=lambda k: (-_MATCH_RANK.get(matches[k][0], 0), k not in certified, k))
    results = []
    for doc_id in ordered[:limit]:
        tier, row = matches[doc_id]
        item = _row(dict(row, source_day=dates.get(row["path"], "")), repo,
                    score=1.0 + (_CERT_BONUS if doc_id in certified else 0.0), backend="local_evidence")
        item.update(certified=doc_id in certified)
        if tier:
            item["match_field"] = tier
        results.append(item)
    return results


def search_formal(repo: Path | str, query: str, *, project: str = "",
                  tags: Any = (), limit: int = 15, source_day: str = "",
                  use_index: bool = True) -> list[dict[str, Any]]:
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
    if use_index and query:
        accepted = search_indexed(repo, query, project=project, tags=wanted_tags,
                                  source_day=source_day, limit=limit)
        if accepted:
            return accepted
    try:
        with knowledge._read_index(repo) as db:
            documents = _valid_documents(db, repo, project)
            if source_day:
                eligible = {row[0] for row in db.execute("SELECT path FROM source WHERE source_day=?", (source_day,))}
                documents = [item for item in documents if item["path"] in eligible]
    except (OSError, RuntimeError, ValueError, sqlite3.Error, ImportError):
        return []
    return _local_tag_hits(documents, repo, query, wanted_tags, limit)


def _prepare_documents(repo: Path, *, seal: bool = False) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    with knowledge._index(repo) as db:
        evidence = _module("evidence")
        evidence.ensure(db)
        synced = evidence.sync(db, repo)
        documents = list(_unified_documents(db, repo))
        if seal:
            dates = {row[0]: row[1] for row in db.execute("SELECT path,source_day FROM source")}
            for item in documents:
                item["source_day"] = dates[item["path"]]
            # The current manifest is committed before remote writes. An old or
            # partially updated index can only serve fragments still sealed here.
            _seal_fragments(db, documents)
    return synced if isinstance(synced, dict) else {"result": synced}, documents


def sync_paths(repo: Path, paths: Iterable[str]) -> int:
    """Best-effort bounded upsert for this distill; explicit sync remains a retry path."""
    paths = tuple(dict.fromkeys(paths))
    elastic = _elastic_for_repo(repo)
    if not paths or not elastic.enabled():
        return 0
    count = 0
    for i in range(0, len(paths), 20):
        with knowledge._index(repo) as db:
            _module("evidence").ensure(db)
            documents = list(_candidate_documents(db, repo, paths=paths[i:i+20]))
            if not documents:
                continue
            db.execute("""CREATE TABLE IF NOT EXISTS es_fragment_manifest (
                        document_id TEXT PRIMARY KEY, fragment_sha TEXT NOT NULL)""")
            chunk_paths = paths[i:i + 20]
            marks = ",".join("?" for _ in chunk_paths)
            active_ids = {str(item["id"]) for item in documents}
            stale_ids = [
                row[0] for row in db.execute(
                    f"""SELECT m.document_id FROM es_fragment_manifest m
                        JOIN prepared_candidate c ON c.id=m.document_id
                        WHERE c.source_path IN ({marks}) AND c.status='superseded'""",
                    chunk_paths,
                ) if row[0] not in active_ids
            ]
            if stale_ids:
                smarks = ",".join("?" for _ in stale_ids)
                db.execute(f"DELETE FROM es_fragment_manifest WHERE document_id IN ({smarks})", stale_ids)
            for item in documents:
                item["source_day"] = db.execute("SELECT source_day FROM source WHERE path=?",
                                                (item["path"],)).fetchone()[0]
            db.executemany("INSERT OR REPLACE INTO es_fragment_manifest VALUES (?,?)",
                           ((item["id"], _fragment_sha(item)) for item in documents))
        if stale_ids:
            elastic.upsert(documents, alias=_vault_alias(repo), delete_ids=stale_ids)
        else:
            elastic.upsert(documents, alias=_vault_alias(repo))
        count += len(documents)
    return count


def rebuild(repo: Path | str) -> dict[str, Any]:
    """Backfill local evidence and explicitly rebuild the optional remote index."""
    repo = Path(repo).resolve()
    elastic = _elastic_for_repo(repo)
    enabled = bool(elastic.enabled())
    synced, documents = _prepare_documents(repo, seal=enabled)
    if enabled:
        elastic.rebuild(documents, alias=_vault_alias(repo))
    return {
        "operation": "rebuild", "enabled": enabled, "documents": len(documents),
        "evidence_sync": synced, "remote_updated": enabled,
    }


def sync(repo: Path | str) -> dict[str, Any]:
    """Backfill local evidence and explicitly synchronize the remote index."""
    repo = Path(repo).resolve()
    elastic = _elastic_for_repo(repo)
    enabled = bool(elastic.enabled())
    synced, documents = _prepare_documents(repo, seal=enabled)
    if enabled:
        elastic.sync(documents, alias=_vault_alias(repo))
    return {
        "operation": "sync", "enabled": enabled, "documents": len(documents),
        "evidence_sync": synced, "remote_updated": enabled,
    }


def status(repo: Path | str) -> dict[str, Any]:
    """Report local valid document counts and dimensions."""
    repo = Path(repo).resolve()
    try:
        with knowledge._read_index(repo) as db:
            documents = _valid_documents(db, repo)
    except (OSError, RuntimeError, ValueError, sqlite3.Error, ImportError):
        documents = []
    try:
        enabled = bool(_elastic_for_repo(repo).enabled())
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
        "enabled": enabled, "alias": _vault_alias(repo) if enabled else None,
        "documents": len(documents), "projects": projects, "document_dimensions": dimensions,
    }
