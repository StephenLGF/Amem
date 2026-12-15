"""Read-only lookup of explicitly staged, unexamined AMem facts."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from amem.store import _lexical_match_score, _query_lexical_terms

INDEX = ".amem/prepared-search-v1.json"
STATUS = "awaiting_exam"
LABEL = "未过考 · 预备库参考"
MAX_NOTE_BYTES = 2 * 1024 * 1024


def _inside_regular(root: Path, relative: str) -> Path | None:
    rel = Path(relative)
    if rel.is_absolute() or any(p in ("", "..") for p in rel.parts):
        return None
    candidate = root / rel
    if candidate.resolve() != candidate or not candidate.is_file():
        return None
    return candidate


def find_prepared(repo: Path, query: str, project: str, limit: int, *, legacy_only: bool = False) -> list[dict]:
    """Only return current staged facts with exact surviving source evidence."""
    root = Path(repo).expanduser().resolve()
    index = _inside_regular(root, INDEX)
    db_path = _inside_regular(root, ".amem/knowledge.sqlite3")
    terms = _query_lexical_terms(query[:500])
    literal = query[:500].strip(' \t\n？?。！!').casefold()
    if not db_path or (not terms and len(literal) < 4) or limit <= 0:
        return []
    try:
        payload = {}
        if index:
            with index.open("rb") as fp:
                raw = fp.read(MAX_NOTE_BYTES + 1)
            if len(raw) <= MAX_NOTE_BYTES:
                stored = json.loads(raw)
                if isinstance(stored, dict) and stored.get("schema") == 1 and isinstance(stored.get("items"), list):
                    payload = stored
        items = [{key:value for key,value in item.items() if key!="candidate_id"}
                 for item in payload.get("items", []) if isinstance(item, dict)]
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            if not legacy_only and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prepared_candidate'").fetchone():
                db.row_factory = sqlite3.Row
                items.extend(dict(row) for row in db.execute(
                    """SELECT c.source_path AS source,c.fingerprint,c.project,c.summary AS text,c.evidence AS quote,
                              c.keywords,c.status,c.id AS candidate_id
                       FROM prepared_candidate AS c JOIN source AS s
                         ON s.path=c.source_path AND s.fingerprint=c.fingerprint AND s.project=c.project
                       WHERE c.origin='distill' AND c.status=? AND s.state=?
                         AND (?='' OR c.project=?) ORDER BY c.created_at DESC LIMIT 8000""",
                    (STATUS, STATUS, project, project),
                ))
        batch = payload.get("review_batch")
        batch = batch if isinstance(batch, str) and re.fullmatch(r"[0-9a-f]{64}", batch) else None
        shortlist = []
        for item in items:
            if not isinstance(item, dict) or item.get("status") != STATUS:
                continue
            source, digest, group, text, quote, keywords = (
                item.get(k) for k in ("source", "fingerprint", "project", "text", "quote", "keywords")
            )
            if (not all(isinstance(v, str) for v in (source, digest, group, text, quote, keywords))
                    or not group or (project and project != group)
                    or not text.strip() or not quote.strip()
                    or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or not source.startswith(("history/", "tasks/", "sessions/inputs/"))
                    or not source.endswith(".md")
                    or any(p.startswith(".") for p in Path(source).parts)):
                continue
            haystack = " ".join((group, text, keywords, quote))
            score = 1.0 if len(literal) >= 4 and literal in haystack.casefold() else _lexical_match_score(haystack, terms)
            if score:
                shortlist.append((score, source, digest, group, text, quote, item.get("candidate_id") or ""))
        results = []
        seen = set()
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            audit_exists = bool(batch and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_batch_disposition'"
            ).fetchone())
            from amem.evolution import bonus
            ranked = [(score, bonus(conn, group, candidate) if candidate else 0, source, digest, group, text, quote)
                      for score, source, digest, group, text, quote, candidate in sorted(shortlist, reverse=True)[:60]]
            for _, cert, source, digest, group, text, quote in sorted(ranked, reverse=True):
                if (source, text) in seen:
                    continue
                row = conn.execute(
                    "SELECT state FROM source WHERE path=? AND fingerprint=? AND project=?",
                    (source, digest, group),
                ).fetchone()
                staged = bool(row and row[0] == STATUS)
                # A source can reappear in the ingestion queue; a still-matching
                # explicit private staging decision remains separate from it.
                if row and row[0] == "pending" and audit_exists:
                    staged = conn.execute(
                        "SELECT 1 FROM manual_batch_disposition WHERE path=? AND fingerprint=?"
                        " AND applied_state=? AND ledger_sha256=?",
                        (source, digest, STATUS, batch),
                    ).fetchone() is not None
                note = _inside_regular(root, source) if staged else None
                if not note:
                    continue
                with note.open("rb") as fp:
                    contents = fp.read(MAX_NOTE_BYTES + 1)
                if (len(contents) > MAX_NOTE_BYTES or hashlib.sha256(contents).hexdigest() != digest
                        or quote not in contents.decode("utf-8", errors="replace")):
                    continue
                seen.add((source, text))
                results.append({
                    "source": source, "project": group, "text": text,
                    "quote": quote, "fingerprint": digest, "status": STATUS, "knowledge_tier": "prepared",
                    "verified": False, "label": "已人工认证 · 预备库参考" if cert else LABEL,
                    "certification_bonus": cert,
                })
                if len(results) >= min(limit, 8):
                    break
        return results
    except (OSError, ValueError, OverflowError, AttributeError, sqlite3.Error):
        # A bad or unavailable staging index is not grounds to relax verification.
        return []
