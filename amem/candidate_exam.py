"""Independent, evidence-bound exams for ``prepared_candidate`` rows.

An exam never promotes a candidate and never writes a formal fact or note.  Its
only durable output is an append-only receipt in the private SQLite index.  The
three model phases are separate JSON completions and run without a write
transaction; candidate and source bindings are checked again before saving.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Optional

from amem.candidate_stage import AWAITING_EXAM
from amem.knowledge import (
    _SummaryEvidenceError,
    _index,
    _read_index,
    _validate_summary_evidence,
)
from amem.llm import complete_json
from amem.redact import redact_text

EXAM_RULES_VERSION = "candidate-exam-v2"
RECEIPT_SCHEMA_VERSION = 2
MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_QUESTIONS = 1
EXAMINABLE_STATUSES = frozenset({AWAITING_EXAM, "promoted", "admitted"})
CURRENT_SOURCE_STATES = frozenset({AWAITING_EXAM, "extracted"})
DIRECTIONS = frozenset({"positive", "negative", "neutral"})
PHASES = ("questioning", "blind_answering", "grading")

SCHEMA = """
CREATE TABLE IF NOT EXISTS candidate_exam_receipt (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    source_fingerprint TEXT NOT NULL,
    rules_version TEXT NOT NULL,
    outcome TEXT NOT NULL,
    passed INTEGER NOT NULL CHECK(passed IN (0,1)),
    reason TEXT NOT NULL,
    audit_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS candidate_exam_latest
ON candidate_exam_receipt(candidate_id,id DESC);
"""

_CANDIDATE_FIELDS = (
    "id", "origin", "identity_key", "source_path", "fingerprint", "project",
    "summary", "keywords", "evidence", "payload",
)
_CANDIDATE_COLUMNS = (
    "id,origin,identity_key,source_path,fingerprint,project,summary,keywords,"
    "evidence,payload,status,created_at"
)
_RECEIPT_COLUMNS = (
    "id,candidate_id,content_sha256,source_fingerprint,rules_version,outcome,"
    "passed,reason,audit_json,created_at"
)
_HEX_256 = re.compile(r"[0-9a-f]{64}")
_QUESTION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_INDUCED_QUESTION = re.compile(
    r"(?:候选|摘要|标准答案|预设答案|待验证结论|自证).{0,24}"
    r"(?:是否|对不对|正确|成立|支持|证明|验证|确认)"
    r"|(?:证明|验证|确认).{0,24}(?:候选|摘要|标准答案|预设答案|待验证结论|自证)"
)


class CandidateExamError(ValueError):
    """An invalid exam request or unavailable candidate index."""


class _SourceError(ValueError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class _ResponseError(ValueError):
    pass


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _as_dict(row: object) -> dict:
    if isinstance(row, dict):
        return dict(row)
    if isinstance(row, sqlite3.Row):
        return {key: row[key] for key in row.keys()}
    if isinstance(row, Mapping):
        return dict(row)
    raise TypeError("候选必须是 sqlite3.Row 或映射")


def _content_hash(candidate: object) -> str:
    row = _as_dict(candidate)
    return _sha256_text(_json({key: row.get(key) for key in _CANDIDATE_FIELDS}))


def ensure_schema(db: sqlite3.Connection) -> None:
    """Create only the exam receipt table; callers control the transaction."""
    db.executescript(SCHEMA)


def _fetch_one(db: sqlite3.Connection, sql: str, parameters: tuple) -> Optional[dict]:
    cursor = db.execute(sql, parameters)
    raw = cursor.fetchone()
    if raw is None:
        return None
    if isinstance(raw, sqlite3.Row):
        return {key: raw[key] for key in raw.keys()}
    return dict(zip((item[0] for item in cursor.description), raw))


def _candidate(db: sqlite3.Connection, candidate_id: str) -> Optional[dict]:
    return _fetch_one(
        db,
        "SELECT " + _CANDIDATE_COLUMNS + " FROM prepared_candidate WHERE id=?",
        (candidate_id,),
    )


def _source_row(db: sqlite3.Connection, source_path: object) -> Optional[dict]:
    if not isinstance(source_path, str) or not source_path or not _table_exists(db, "source"):
        return None
    return _fetch_one(
        db,
        "SELECT path,fingerprint,project,state FROM source WHERE path=?",
        (source_path,),
    )


def _read_regular_source(repo: Path, relative: object, fingerprint: object) -> str:
    """Read a current Vault source without following any symlink component."""
    if not isinstance(relative, str) or not relative or len(relative) > 1024:
        raise _SourceError("missing_source_reference")
    if "\\" in relative or relative.startswith("/") or "\x00" in relative:
        raise _SourceError("source_outside_vault")
    path = PurePosixPath(relative)
    parts = path.parts
    if (not parts or path.suffix != ".md"
            or any(part in {"", ".", ".."} or part.startswith(".") for part in parts)):
        raise _SourceError("source_outside_vault")
    if not isinstance(fingerprint, str) or _HEX_256.fullmatch(fingerprint) is None:
        raise _SourceError("source_fingerprint_mismatch")

    try:
        root = repo.resolve(strict=True)
        candidate = root.joinpath(*parts)
        candidate.relative_to(root)
        current = root
        info = None
        for index, part in enumerate(parts):
            current = current / part
            info = os.lstat(current)
            if stat.S_ISLNK(info.st_mode):
                raise _SourceError("source_symlink")
            if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
                raise _SourceError("source_not_regular_file")
        if info is None or not stat.S_ISREG(info.st_mode):
            raise _SourceError("source_not_regular_file")
        resolved = candidate.resolve(strict=True)
        if resolved != candidate or not resolved.is_relative_to(root):
            raise _SourceError("source_outside_vault")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(str(candidate), flags)
        try:
            opened = os.fstat(descriptor)
            if (not stat.S_ISREG(opened.st_mode)
                    or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)):
                raise _SourceError("source_not_regular_file")
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                raw = handle.read(MAX_SOURCE_BYTES + 1)
        finally:
            os.close(descriptor)
        after = os.lstat(candidate)
        if (stat.S_ISLNK(after.st_mode) or not stat.S_ISREG(after.st_mode)
                or (after.st_dev, after.st_ino) != (info.st_dev, info.st_ino)):
            raise _SourceError("source_changed_during_read")
    except _SourceError:
        raise
    except FileNotFoundError as exc:
        raise _SourceError("source_missing") from exc
    except (OSError, ValueError, RuntimeError) as exc:
        raise _SourceError("source_unreadable") from exc
    if len(raw) > MAX_SOURCE_BYTES:
        raise _SourceError("source_too_large")
    if hashlib.sha256(raw).hexdigest() != fingerprint:
        raise _SourceError("source_fingerprint_mismatch")
    try:
        return raw.decode("utf-8")
    except UnicodeError as exc:
        raise _SourceError("source_encoding_error") from exc


def _inspect_candidate(repo: Path, candidate: dict, source: Optional[dict], *,
                       verify_original: bool = True) -> dict:
    """Return an eligibility decision and, only when eligible, the source text."""
    status = candidate.get("status")
    if status not in EXAMINABLE_STATUSES:
        return {"ok": False, "reason": "candidate_status_requires_manual_review"}
    if candidate.get("origin") != "distill":
        return {"ok": False, "reason": "submission_requires_manual_review"}
    project = candidate.get("project")
    summary = candidate.get("summary")
    evidence = candidate.get("evidence")
    source_path = candidate.get("source_path")
    fingerprint = candidate.get("fingerprint")
    if not isinstance(project, str) or not project.strip():
        return {"ok": False, "reason": "project_mismatch"}
    if not isinstance(summary, str) or not summary.strip():
        return {"ok": False, "reason": "missing_candidate_summary"}
    if not isinstance(source_path, str) or not source_path or not isinstance(fingerprint, str) or not fingerprint:
        return {"ok": False, "reason": "missing_source_reference"}
    if not isinstance(evidence, str) or not evidence.strip() or evidence != evidence.strip():
        return {"ok": False, "reason": "missing_verbatim_evidence"}
    if PurePosixPath(source_path).parts and PurePosixPath(source_path).parts[0] in {"tasks", "evals"}:
        return {"ok": False, "reason": "working_material_requires_manual_review"}
    if source is None:
        return {"ok": False, "reason": "current_source_missing"}
    if source.get("project") != project:
        return {"ok": False, "reason": "project_mismatch"}
    if source.get("fingerprint") != fingerprint:
        return {"ok": False, "reason": "source_fingerprint_mismatch"}
    if source.get("state") not in CURRENT_SOURCE_STATES:
        return {"ok": False, "reason": "source_state_requires_manual_review"}
    if not verify_original:
        return {"ok": True, "reason": ""}
    try:
        text = _read_regular_source(repo, source_path, fingerprint)
    except _SourceError as exc:
        return {"ok": False, "reason": exc.reason}
    if evidence not in text:
        return {"ok": False, "reason": "evidence_not_in_original"}
    try:
        # Reuse the existing literal, numeric, polarity and scoped-condition guard.
        _validate_summary_evidence(summary, evidence)
    except _SummaryEvidenceError as exc:
        reason = {
            "missing_literal": "candidate_literal_mismatch",
            "unsupported_direction": "candidate_direction_mismatch",
            "low_cjk_overlap": "candidate_evidence_insufficient",
        }.get(exc.reason, "candidate_evidence_insufficient")
        return {"ok": False, "reason": reason}
    return {"ok": True, "reason": "", "source_text": text}


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _latest_receipt(db: sqlite3.Connection, candidate_id: str) -> Optional[dict]:
    table = _table_exists(db, "candidate_exam_receipt")
    if not table:
        return None
    return _fetch_one(
        db,
        "SELECT " + _RECEIPT_COLUMNS + " FROM candidate_exam_receipt "
        "WHERE candidate_id=? ORDER BY id DESC LIMIT 1",
        (candidate_id,),
    )


def _valid_pass_audit(audit_json: object) -> Optional[dict]:
    if not isinstance(audit_json, str):
        return None
    try:
        audit = json.loads(audit_json)
    except (TypeError, ValueError):
        return None
    expected_keys = {
        "schema_version", "phases", "failure_phase", "question_count",
        "items", "writeback_rechecked",
    }
    if not isinstance(audit, dict) or set(audit) != expected_keys:
        return None
    if (type(audit.get("schema_version")) is not int
            or audit.get("schema_version") != RECEIPT_SCHEMA_VERSION
            or audit.get("phases") != list(PHASES)
            or audit.get("failure_phase") is not None
            or audit.get("writeback_rechecked") is not True):
        return None
    count = audit.get("question_count")
    items = audit.get("items")
    if type(count) is not int or not 1 <= count <= MAX_QUESTIONS or not isinstance(items, list) or len(items) != count:
        return None
    item_keys = {
        "id", "question", "expected_answer", "blind_answer", "evidence",
        "direction", "number", "conditions", "answer_correct",
        "candidate_supported", "verdict", "reason",
    }
    for item in items:
        if not isinstance(item, dict) or set(item) != item_keys or item.get("verdict") != "passed":
            return None
        if (not isinstance(item.get("id"), str) or _QUESTION_ID.fullmatch(item["id"]) is None
                or item.get("direction") not in DIRECTIONS
                or type(item.get("answer_correct")) is not bool
                or type(item.get("candidate_supported")) is not bool
                or not item["answer_correct"] or not item["candidate_supported"]):
            return None
        for key, maximum, empty in (
            ("question", 500, False), ("expected_answer", 2000, False),
            ("blind_answer", 4000, False), ("evidence", 4000, False),
            ("number", 200, True), ("reason", 500, True),
        ):
            value = item.get(key)
            if not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip()):
                return None
        conditions = item.get("conditions")
        if (not isinstance(conditions, list) or len(conditions) > 8
                or any(not isinstance(value, str) or not value.strip() or len(value) > 300
                       for value in conditions)):
            return None
    return audit


def valid_receipt(
    db: sqlite3.Connection,
    candidate: object,
    *,
    rules_version: str = EXAM_RULES_VERSION,
    repo: Optional[Path] = None,
) -> Optional[dict]:
    """Return the latest receipt only if it is a currently valid pass.

    ``candidate`` may be a prepared_candidate row/mapping or its id.  This
    function uses the supplied connection and performs no schema or other write,
    so a later controlled promotion can call it inside its own transaction.
    A newer failure, changed content/source binding, or older rules version
    invalidates every earlier pass.  Supplying ``repo`` additionally rechecks
    the ordinary Vault file and verbatim evidence without opening a connection.
    """
    if not _table_exists(db, "prepared_candidate") or not _table_exists(db, "source"):
        return None
    row = _candidate(db, candidate) if isinstance(candidate, str) else _as_dict(candidate)
    if (row is None or row.get("status") not in EXAMINABLE_STATUSES
            or row.get("origin") != "distill"):
        return None
    source = _source_row(db, row.get("source_path"))
    if (source is None or source.get("fingerprint") != row.get("fingerprint")
            or source.get("project") != row.get("project")
            or source.get("state") not in CURRENT_SOURCE_STATES):
        return None
    original = None
    if repo is not None:
        inspection = _inspect_candidate(Path(repo).expanduser().resolve(), row, source)
        if not inspection["ok"]:
            return None
        original = inspection["source_text"]
    candidate_id = row.get("id")
    if not isinstance(candidate_id, str) or not candidate_id:
        return None
    receipt = _latest_receipt(db, candidate_id)
    if receipt is None:
        return None
    if (receipt.get("content_sha256") != _content_hash(row)
            or receipt.get("source_fingerprint") != row.get("fingerprint")
            or receipt.get("rules_version") != rules_version
            or receipt.get("outcome") != "passed"
            or receipt.get("passed") != 1
            or receipt.get("reason") != "passed"):
        return None
    if (_HEX_256.fullmatch(str(receipt.get("content_sha256") or "")) is None
            or _HEX_256.fullmatch(str(receipt.get("source_fingerprint") or "")) is None):
        return None
    audit = _valid_pass_audit(receipt.get("audit_json"))
    if audit is None:
        return None
    try:
        qs = [dict(item, answer=item["expected_answer"]) for item in audit["items"]]
        _bind_questions(qs, row["summary"], row["evidence"], original)
        if any(item["evidence"] != item["_claim"]["span"] or item["blind_answer"].rstrip().endswith(("?", "？")) or
               _claim_canonical(item["blind_answer"]) not in {item["_claim"]["full"], item["_claim"]["slot"]}
               for item in qs):
            return None
    except (KeyError, TypeError, _ResponseError):
        return None
    result = dict(receipt)
    result["audit"] = audit
    result["passed"] = True
    return result


def list_candidates(
    repo: Path,
    project: str = "",
    status: Optional[str] = AWAITING_EXAM,
    limit: Optional[int] = 100,
    include_promoted: bool = False,
    *, offset: int = 0, metadata_page: bool = False,
) -> list | dict:
    """List prepared candidates with read-only eligibility and latest results."""
    if not isinstance(project, str) or (status is not None and not isinstance(status, str)):
        raise CandidateExamError("项目或状态筛选条件无效")
    if limit is not None and (type(limit) is not int or not 0 <= limit <= 500):
        raise CandidateExamError("limit 必须是 0–500 的整数或 None")
    if type(offset) is not int or not 0 <= offset <= 2**63 - 1:
        raise CandidateExamError("offset 必须是非负整数")
    if limit == 0 and not metadata_page:
        return []
    empty = {"total": 0, "count": 0, "offset": offset, "limit": limit,
             "has_more": False, "candidates": []} if metadata_page else []
    root = Path(repo).expanduser().resolve()
    database = root / ".amem" / "knowledge.sqlite3"
    if not database.is_file():
        return empty
    clauses = []
    parameters = []
    if project:
        clauses.append("project=?")
        parameters.append(project)
    if include_promoted:
        if status != AWAITING_EXAM:
            if status:
                clauses.append("status=?")
                parameters.append(status)
        else:
            placeholders = ",".join("?" for _ in EXAMINABLE_STATUSES)
            clauses.append("status IN (" + placeholders + ")")
            parameters.extend(sorted(EXAMINABLE_STATUSES))
    elif status:
        clauses.append("status=?")
        parameters.append(status)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    sql = ("SELECT " + _CANDIDATE_COLUMNS + " FROM prepared_candidate" + where
           + " ORDER BY created_at DESC,id LIMIT ? OFFSET ?")
    with _read_index(root) as db:
        if not _table_exists(db, "prepared_candidate"):
            return empty
        if metadata_page:
            db.execute("BEGIN")
            total = db.execute("SELECT COUNT(*) FROM prepared_candidate" + where, parameters).fetchone()[0]
        raw_rows = db.execute(sql, (*parameters, -1 if limit is None else limit, offset)).fetchall()
        rows = [_as_dict(row) for row in raw_rows]
        results = []
        for row in rows:
            source = _source_row(db, row.get("source_path"))
            inspection = _inspect_candidate(root, row, source, verify_original=not metadata_page)
            latest = _latest_receipt(db, row["id"])
            results.append({
                key: row.get(key) for key in (
                    "id", "origin", "identity_key", "source_path", "fingerprint",
                    "project", "summary", "keywords", "evidence", "status", "created_at",
                )
            })
            results[-1].update({
                "content_sha256": _content_hash(row),
                "exam_eligible": inspection["ok"],
                "review_required": not inspection["ok"],
                "review_reason": inspection["reason"] or None,
                "latest_receipt_id": latest.get("id") if latest else None,
                "latest_outcome": latest.get("outcome") if latest else None,
                "latest_reason": latest.get("reason") if latest else None,
            })
            if metadata_page:
                candidate_matches = bool(inspection["ok"] and latest and
                    latest["outcome"] == "passed" and valid_receipt(db, row) is not None)
                if not inspection["ok"]:
                    phase = "review_required"
                elif not latest:
                    phase = "not_examined"
                elif latest["outcome"] == "manual_review":
                    phase = "review_required"
                elif latest["outcome"] != "passed":
                    phase = "exam_failed" if latest["reason"] == "not_explicit_pass" else "pending_review"
                elif not candidate_matches:
                    phase = "invalid_pass"
                else:
                    phase = "pass_recorded_unverified"
                results[-1].update(
                    queue_state=phase, source_verified=False,
                    receipt_matches_metadata=candidate_matches,
                    valid_pass=None if candidate_matches else False,
                )
            else:
                results[-1]["valid_pass"] = valid_receipt(db, row, repo=root) is not None
        if metadata_page:
            return {"total": total, "count": len(results), "offset": offset, "limit": limit,
                    "has_more": offset + len(results) < total, "candidates": results}
        return results


def _text(value: object, field: str, maximum: int, *, empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip()):
        raise _ResponseError(field)
    if value != value.strip():
        raise _ResponseError(field)
    return value.strip()


def _compact(value: str) -> str:
    return "".join(value.split()).casefold()


def _claim_canonical(text: str) -> str:
    text = text.strip()
    original = text
    ascii_token = re.compile(r"[A-Za-z0-9_]")
    text = re.sub(r"\s+", lambda m: " " if (
        m.start() > 0 and m.end() < len(original)
        and ascii_token.fullmatch(original[m.start() - 1])
        and ascii_token.fullmatch(original[m.end()])
    ) else "", original).rstrip("。.!！?？")
    # Finite count-predicate paraphrase only; never rewrite a subject or slot.
    text = re.sub(r"包含(?=[0-9]+(?:\.[0-9]+)?(?:个)?(?:阶段|步骤)(?:[，,]|$))", "有", text)
    return text.replace(",", "，").replace("，且仅适用于", "，仅适用于")



def _claim_contract(summary: str, citation: str) -> dict:
    if summary.rstrip().endswith(("?", "？")):
        raise _ResponseError("candidate_is_question")
    canonical = _claim_canonical(summary)
    matches = [
        part.strip() for part in re.split(r"(?<=[。！？!?])\s*|(?<=\.)\s+|[；;\n]", citation)
        if part.strip() and not part.strip().endswith(("?", "？")) and _claim_canonical(part) == canonical
    ]
    if len(matches) != 1:
        raise _ResponseError("unprovable_claim_span")
    span = matches[0]
    claim = _claim_canonical(span)
    numeric = re.fullmatch(r"(.+?)有([0-9]+(?:\.[0-9]+)?)(个)?(阶段|步骤)(?:，仅适用于(.+环境))?", claim)
    if numeric:
        subject, count, classifier, unit, environment = numeric.groups()
        condition = "仅适用于" + environment if environment else ""
        condition_literal = re.search(r"仅适用于[^。！？.!?；;]+", span)
        number_literal = re.search(r"[0-9]+(?:\.[0-9]+)?\s*(?:个\s*)?(?:阶段|步骤)", span)
        if not number_literal or bool(condition_literal) != bool(condition):
            raise _ResponseError("unprovable_condition_or_number")
        number = count + (classifier or "") + unit
        question = subject + "有几个" + unit + ("，适用于什么环境？" if condition else "？")
        return {"span": span, "question": question, "full": claim,
                "slot": number + ("，" + condition if condition else ""), "number": number,
                "number_literal": number_literal.group(), "direction": "neutral",
                "conditions": [_compact(condition_literal.group())] if condition_literal else []}
    # Other confident single-clause claims use a predicate-anchored fill slot.
    # Unknown numbers or conditional/multi-clause grammar stays for manual review.
    if re.search(r"[0-9，：、/]|(?:仅|只在|如果|除非|否则|当.+时|在.+下)", claim):
        raise _ResponseError("unprovable_claim_grammar")
    match = re.fullmatch(r"(.{2,35}?)(不需要|不要求|需要|要求|禁止|必须|支持|采用|保留)(.{2,60})", claim)
    if not match:
        raise _ResponseError("unprovable_claim_predicate")
    subject, predicate, slot = match.groups()
    return {"span": span, "question": f"{subject}{predicate}什么？", "full": claim,
            "slot": slot, "number": "", "number_literal": "",
            "direction": ("negative" if predicate in {"不需要", "不要求", "禁止"} else
                          "positive" if predicate == "支持" else "neutral"), "conditions": []}


def _source_has_unique_claim(source: str, contract: dict) -> bool:
    """Accept only a complete positive-context span, not an embedded substring."""
    found = 0
    fence = None
    nonassertive_section = None
    for raw in source.splitlines():
        line = raw.strip()
        opening = re.match(r"^(`{3,}|~{3,})", line)
        if opening:
            marker = opening.group()
            if fence is None:
                fence = marker
            elif marker.startswith(fence) and re.fullmatch(r"[`~]+", line):
                fence = None
            continue
        if fence is not None or line.startswith(">"):
            continue
        heading = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading:
            depth = len(heading[1])
            if nonassertive_section is not None and depth <= nonassertive_section:
                nonassertive_section = None
            if re.search(r"示例|反例|举例|错误|未验证|假设|引用|example|counterexample|fixture", heading[2], re.I):
                nonassertive_section = depth
            continue
        if nonassertive_section is not None:
            continue
        line = re.sub(r"^[-*+]\s+", "", line)
        if re.search(r'[`“”"「」『』]|示例|反例|举例|假设|未验证|不成立', line):
            continue
        for part in re.split(r"(?<=[。！？!?])\s*|(?<=\.)\s+", line):
            if (part.strip() == contract["span"] and
                    not part.strip().endswith(("?", "？")) and
                    _claim_canonical(part) == contract["full"]):
                found += 1
    return found == 1


def _bind_questions(questions: list, summary: str, candidate_evidence: str, source: str | None = None) -> None:
    contract = _claim_contract(summary, candidate_evidence)
    if source is not None and not _source_has_unique_claim(source, contract):
        raise _ResponseError("claim_is_not_unique_complete_source_assertion")
    for item in questions:
        if (_compact(item["question"]).rstrip("?？") != _compact(contract["question"]).rstrip("?？")
                or contract["span"] not in item["evidence"]
                or _claim_canonical(item["evidence"]) != contract["full"]
                or item["answer"].rstrip().endswith(("?", "？"))
                or _claim_canonical(item["answer"]) not in {contract["full"], contract["slot"]}
                or _claim_canonical(item["number"]) != contract["number"]
                or item["direction"] != contract["direction"]
                or list(map(_compact, item["conditions"])) != contract["conditions"]):
            raise _ResponseError("question_not_bound_to_candidate")
        item["_claim"] = contract


def _validate_questions(payload: object, source: str, summary: str) -> list:
    if not isinstance(payload, dict) or set(payload) != {"questions"}:
        raise _ResponseError("questions")
    raw_questions = payload["questions"]
    if not isinstance(raw_questions, list) or not 1 <= len(raw_questions) <= MAX_QUESTIONS:
        raise _ResponseError("questions")
    fields = {"id", "question", "answer", "evidence", "direction", "number", "conditions"}
    questions = []
    seen_ids = set()
    seen_questions = set()
    for raw in raw_questions:
        if not isinstance(raw, dict) or set(raw) != fields:
            raise _ResponseError("question_fields")
        identifier = _text(raw["id"], "id", 64)
        if _QUESTION_ID.fullmatch(identifier) is None or identifier in seen_ids:
            raise _ResponseError("question_id")
        question = _text(raw["question"], "question", 500)
        answer = _text(raw["answer"], "answer", 2000)
        evidence = _text(raw["evidence"], "evidence", 4000)
        direction = raw["direction"]
        number = _text(raw["number"], "number", 200, empty=True)
        conditions = raw["conditions"]
        if not isinstance(direction, str) or direction not in DIRECTIONS:
            raise _ResponseError("direction")
        if not isinstance(conditions, list) or len(conditions) > 8:
            raise _ResponseError("conditions")
        conditions = [_text(item, "condition", 300) for item in conditions]
        if evidence not in source or any(condition not in source for condition in conditions):
            raise _ResponseError("question_evidence")
        if number and number not in source:
            raise _ResponseError("question_number")
        normalized = _compact(question)
        if normalized in seen_questions:
            raise _ResponseError("duplicate_question")
        if _INDUCED_QUESTION.search(question):
            raise _ResponseError("induced_question")
        for leaked in (answer, evidence, summary):
            compact = _compact(leaked)
            if len(compact) >= 4 and compact in normalized:
                raise _ResponseError("question_contains_answer")
        try:
            _validate_summary_evidence(answer, evidence)
        except _SummaryEvidenceError as exc:
            raise _ResponseError("answer_evidence") from exc
        seen_ids.add(identifier)
        seen_questions.add(normalized)
        questions.append({
            "id": identifier, "question": question, "answer": answer,
            "evidence": evidence, "direction": direction, "number": number,
            "conditions": conditions,
        })
    return questions


def _validate_answers(payload: object, questions: list) -> dict:
    if not isinstance(payload, dict) or set(payload) != {"answers"}:
        raise _ResponseError("answers")
    raw_answers = payload["answers"]
    if not isinstance(raw_answers, list) or len(raw_answers) != len(questions):
        raise _ResponseError("answers")
    expected = {question["id"] for question in questions}
    answers = {}
    for raw in raw_answers:
        if not isinstance(raw, dict) or set(raw) != {"id", "answer"}:
            raise _ResponseError("answer_fields")
        identifier = _text(raw["id"], "answer_id", 64)
        if identifier not in expected or identifier in answers:
            raise _ResponseError("answer_id")
        answers[identifier] = _text(raw["answer"], "answer", 4000)
    if set(answers) != expected:
        raise _ResponseError("answer_ids")
    return answers


def _validate_grading(payload: object, questions: list, answers: dict, source: str) -> tuple:
    fields = {
        "id", "answer_correct", "candidate_supported", "evidence", "direction",
        "number", "conditions", "reason",
    }
    if (not isinstance(payload, dict) or set(payload) != {"passed", "results"}
            or type(payload["passed"]) is not bool or not isinstance(payload["results"], list)
            or len(payload["results"]) != len(questions)):
        raise _ResponseError("grading")
    expected = {question["id"]: question for question in questions}
    seen = set()
    results = []
    for raw in payload["results"]:
        if not isinstance(raw, dict) or set(raw) != fields:
            raise _ResponseError("grading_fields")
        identifier = _text(raw["id"], "grading_id", 64)
        if identifier not in expected or identifier in seen:
            raise _ResponseError("grading_id")
        question = expected[identifier]
        if (type(raw["answer_correct"]) is not bool
                or type(raw["candidate_supported"]) is not bool):
            raise _ResponseError("grading_verdict")
        evidence = _text(raw["evidence"], "grading_evidence", 4000)
        number = _text(raw["number"], "grading_number", 200, empty=True)
        conditions = raw["conditions"]
        reason = _text(raw["reason"], "grading_reason", 500, empty=True)
        if not isinstance(conditions, list):
            raise _ResponseError("grading_conditions")
        conditions = [_text(item, "grading_condition", 300) for item in conditions]
        if evidence not in source:
            raise _ResponseError("grading_evidence_literal")
        if (raw["direction"] != question["direction"] or number != question["number"]
                or conditions != question["conditions"]):
            raise _ResponseError("grading_claim_mismatch")
        contract = question["_claim"]
        if (evidence != contract["span"]
                or answers[identifier].rstrip().endswith(("?", "？"))
                or _claim_canonical(answers[identifier]) not in {contract["full"], contract["slot"]}):
            raise _ResponseError("blind_answer_not_bound_to_candidate")
        passed = bool(payload["passed"] and raw["answer_correct"] and raw["candidate_supported"])
        results.append({
            "question": question, "answer": answers[identifier], "evidence": evidence,
            "answer_correct": raw["answer_correct"],
            "candidate_supported": raw["candidate_supported"],
            "passed": passed, "reason": reason,
        })
        seen.add(identifier)
    if seen != set(expected):
        raise _ResponseError("grading_ids")
    return all(item["passed"] for item in results), results


_QUESTION_INSTRUCTION = (
    "你是独立命题人。根据原文为一个候选知识结论命制 1 个开放式问题，问题须是同一原文单句的谓词填空：保留主题和谓词，以“什么”询问宾语；阶段或步骤数加仅限环境的句子问“有几个阶段/步骤，适用于什么环境？”。evidence 只引用支持候选的一句，问题不得复制候选摘要、"
    "标准答案或引文，不得要求证明候选正确，不得诱导自证。每题给出独立标准答案和原文逐字 evidence。"
    "direction：支持为 positive，不要求/不需要/禁止为 negative，其余支持的句式为 neutral；number 填答案中需在原文核验的数值及单位，无数值填空字符串；"
    "conditions 逐字列出原文中的适用条件数组，无条件为空数组。严格返回 "
    '{"questions":[{"id":"q1","question":"...","answer":"...","evidence":"...",'
    '"direction":"neutral","number":"","conditions":[]}]}，不得有额外字段。'
)
_ANSWER_INSTRUCTION = (
    "你是没有候选摘要、标准答案和评分上下文的盲答考生。只能依据本次给出的原文逐题独立作答，"
    "不得猜测候选结论。严格返回 {\"answers\":[{\"id\":\"q1\",\"answer\":\"...\"}]}，不得有额外字段。"
)
_GRADING_INSTRUCTION = (
    "你是独立判卷人。逐题对照原文、标准答案、盲答和候选摘要，核验引文逐字存在、极性方向、全部数值及单位、"
    "适用条件。证据不足或不明确必须失败。direction、number、conditions 必须与命题字段完全一致，evidence 必须"
    "逐字摘自原文。answer_correct 表示盲答正确，candidate_supported 表示候选摘要被原文明确支持；只有全部通过"
    "且整体 passed=true 才通过。严格返回 {\"passed\":false,\"results\":[{\"id\":\"q1\","
    "\"answer_correct\":false,\"candidate_supported\":false,\"evidence\":\"...\","
    "\"direction\":\"neutral\",\"number\":\"\",\"conditions\":[],\"reason\":\"...\"}]}，不得有额外字段。"
)


def _timeout(exc: BaseException) -> bool:
    pending = [exc]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, TimeoutError):
            return True
        text = str(current).casefold()
        if any(marker in text for marker in ("timeout", "timed out", "超时")):
            return True
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        elif current.__context__ is not None:
            pending.append(current.__context__)
    return False


def _audit(phases: list, failure_phase: Optional[str], question_count: int = 0, items: Optional[list] = None) -> dict:
    return {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "phases": list(phases),
        "failure_phase": failure_phase,
        "question_count": question_count,
        "items": list(items or []),
        "writeback_rechecked": False,
    }


def _audit_items(results: list) -> list:
    """Retain only the redacted artifacts needed to review each verdict."""
    return [{
        "id": item["question"]["id"],
        "question": redact_text(item["question"]["question"]),
        "expected_answer": redact_text(item["question"]["answer"]),
        "blind_answer": redact_text(item["answer"]),
        "evidence": redact_text(item["evidence"]),
        "direction": item["question"]["direction"],
        "number": redact_text(item["question"]["number"]),
        "conditions": [redact_text(value) for value in item["question"]["conditions"]],
        "answer_correct": item["answer_correct"],
        "candidate_supported": item["candidate_supported"],
        "verdict": "passed" if item["passed"] else "failed",
        "reason": redact_text(item["reason"]),
    } for item in results]


def _conduct_exam(candidate: dict, source: str, completion) -> tuple:
    phases = []
    summary = candidate["summary"]
    evidence = candidate["evidence"]
    try:
        phases.append("questioning")
        generated = completion(_QUESTION_INSTRUCTION, {
            "candidate_summary": summary,
            "candidate_evidence": evidence,
            "source": source,
            "rules_version": EXAM_RULES_VERSION,
        })
        questions = _validate_questions(generated, source, summary)
        _bind_questions(questions, summary, evidence, source)
    except Exception as exc:
        reason = ("questioning_timeout" if _timeout(exc) else
                  "invalid_questioning_response" if isinstance(exc, _ResponseError) else
                  "questioning_model_error")
        return "failed", reason, _audit(phases, "questioning")

    try:
        phases.append("blind_answering")
        # Deliberately the only two data fields: no summary, expected answer,
        # citation selected by the question writer, or grading information.
        blind_payload = {
            "questions": [{"id": item["id"], "question": item["question"]} for item in questions],
            "source": source,
        }
        answered = completion(_ANSWER_INSTRUCTION, blind_payload)
        answers = _validate_answers(answered, questions)
    except Exception as exc:
        reason = ("blind_answer_timeout" if _timeout(exc) else
                  "invalid_blind_answer_response" if isinstance(exc, _ResponseError) else
                  "blind_answer_model_error")
        return "failed", reason, _audit(phases, "blind_answering", len(questions))

    try:
        phases.append("grading")
        grading_payload = {
            "candidate_summary": summary,
            "candidate_evidence": evidence,
            "questions": [{key: value for key, value in item.items() if key != "_claim"} for item in questions],
            "answers": [{"id": item["id"], "answer": answers[item["id"]]} for item in questions],
            "source": source,
            "rules_version": EXAM_RULES_VERSION,
        }
        graded = completion(_GRADING_INSTRUCTION, grading_payload)
        passed, results = _validate_grading(graded, questions, answers, source)
    except Exception as exc:
        reason = ("grading_timeout" if _timeout(exc) else
                  "invalid_grading_response" if isinstance(exc, _ResponseError) else
                  "grading_model_error")
        return "failed", reason, _audit(phases, "grading", len(questions))
    items = _audit_items(results)
    if not passed:
        return "failed", "not_explicit_pass", _audit(phases, "grading", len(questions), items)
    return "passed", "passed", _audit(phases, None, len(questions), items)


def _same_source(left: Optional[dict], right: Optional[dict]) -> bool:
    keys = ("path", "fingerprint", "project", "state")
    if left is None or right is None:
        return left is None and right is None
    return all(left.get(key) == right.get(key) for key in keys)


def _save_receipt(
    repo: Path,
    snapshot: dict,
    initial_source: Optional[dict],
    initial_inspection: dict,
    outcome: str,
    reason: str,
    audit: dict,
) -> dict:
    """Recheck every binding under the write transaction, then append only."""
    content_sha256 = _content_hash(snapshot)
    source_fingerprint = snapshot.get("fingerprint")
    if not isinstance(source_fingerprint, str):
        source_fingerprint = ""
    with _index(repo) as db:
        ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        current = _candidate(db, snapshot["id"])
        current_source = _source_row(db, snapshot.get("source_path"))
        rechecked = bool(
            current is not None
            and current.get("status") == snapshot.get("status")
            and _content_hash(current) == content_sha256
            and _same_source(initial_source, current_source)
        )
        if rechecked and initial_inspection["ok"]:
            final_inspection = _inspect_candidate(repo, current, current_source)
            rechecked = bool(
                final_inspection["ok"]
                and final_inspection["source_text"] == initial_inspection["source_text"]
            )
        audit["writeback_rechecked"] = rechecked
        if not rechecked:
            outcome = "failed"
            reason = "writeback_recheck_failed"
        passed = outcome == "passed"
        created_at = datetime.now().astimezone().isoformat(timespec="seconds")
        cursor = db.execute(
            """INSERT INTO candidate_exam_receipt
               (candidate_id,content_sha256,source_fingerprint,rules_version,outcome,
                passed,reason,audit_json,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                snapshot["id"], content_sha256, source_fingerprint, EXAM_RULES_VERSION,
                outcome, int(passed), reason, _json(audit), created_at,
            ),
        )
        receipt_id = cursor.lastrowid
    return {
        "receipt_id": receipt_id,
        "candidate_id": snapshot["id"],
        "content_sha256": content_sha256,
        "source_fingerprint": source_fingerprint,
        "rules_version": EXAM_RULES_VERSION,
        "outcome": outcome,
        "passed": passed,
        "reason": reason,
        "audit": audit,
        "created_at": created_at,
        "promoted": False,
        "formal_written": False,
    }


def run_exam(
    repo: Path,
    candidate_id: str,
    *,
    completion=None,
    project: str = "",
) -> dict:
    """Exam exactly one candidate and append an auditable, non-promoting receipt."""
    if not isinstance(candidate_id, str) or not candidate_id.strip() or candidate_id != candidate_id.strip():
        raise CandidateExamError("candidate_id 必须是非空字符串")
    if not isinstance(project, str):
        raise CandidateExamError("project 必须是字符串")
    root = Path(repo).expanduser().resolve()
    database = root / ".amem" / "knowledge.sqlite3"
    if not database.is_file():
        raise CandidateExamError("未找到预备候选 SQLite 索引")
    with _read_index(root) as db:
        if not _table_exists(db, "prepared_candidate"):
            raise CandidateExamError("候选不存在")
        snapshot = _candidate(db, candidate_id)
        if snapshot is None:
            raise CandidateExamError("候选不存在")
        initial_source = _source_row(db, snapshot.get("source_path"))
        # Candidates recorded by the new distiller use the disagreement
        # resolver instead of producing a legacy promotion-eligible receipt.
        from amem.evolution import accepted_anchors, confirm, examine, explicit_value_support
        tracked = _table_exists(db, "evolving_claim") and db.execute(
            "SELECT 1 FROM evolving_claim WHERE candidate=?",
            (candidate_id,),
        ).fetchone()
        use_evolution = tracked or (completion is None and os.getenv("AMEM_LEGACY_EXAM") != "1")
        anchor = anchor_source = None
        if use_evolution:
            if project and snapshot.get("project") != project:
                raise CandidateExamError("候选项目与指定项目不一致")
            group = snapshot["project"]
            entry = examine(db, group, candidate_id)
            if entry["state"] == "needs_exam":
                accepted = accepted_anchors(db, group, entry)
                if accepted:
                    anchor = _candidate(db, accepted[0])
                    anchor_source = _source_row(db, anchor["source_path"])
    if use_evolution:
        result = {"candidate_id":candidate_id,"status":entry["state"],"outcome":entry["state"],
                  "reason":"分歧检查不会产生晋级回执","passed":False,"evolution":entry,
                  "receipt_id":None,"formal_written":False}
        if entry["state"] != "needs_exam":
            return result
        inspection = _inspect_candidate(root, anchor, anchor_source) if anchor else {"ok":False}
        if not inspection["ok"]:
            return {**result,"status":"pending_evidence","outcome":"pending_evidence",
                    "reason":"缺少可复核且范围一致的代码或正式文档依据"}
        # No generative model is invoked for adjudication. Only an exact,
        # current, scoped assertion that differentiates the disputed values counts.
        with _index(root) as db:
            db.execute("BEGIN IMMEDIATE")
            fresh = _candidate(db, anchor["id"])
            fresh_source = _source_row(db, anchor["source_path"])
            if not fresh or _content_hash(fresh) != _content_hash(anchor) or not _same_source(fresh_source,anchor_source):
                return {**result,"status":"pending_evidence","outcome":"pending_evidence","reason":"依据版本已变化"}
            if not _inspect_candidate(root, fresh, fresh_source)["ok"]:
                return {**result,"status":"pending_evidence","outcome":"pending_evidence","reason":"依据原文已变化"}
            latest = examine(db, group, candidate_id)
            if latest.get("case_id")!=entry["case_id"] or anchor["id"] not in accepted_anchors(db,group,latest):
                return {**result,"status":"pending_review","outcome":"pending_review","reason":"分歧已变化"}
            if not explicit_value_support(db, anchor["id"], latest, fresh["evidence"]):
                return {**result,"status":"pending_review","outcome":"pending_review",
                        "reason":"可信引文未明确区分这两种说法"}
            anchor_case = examine(db, group, anchor["id"])
            certification = confirm(db, group, anchor["id"], anchor_case["case_id"],
                                    "可信原文判定："+fresh["fingerprint"])
        return {**result,**certification,"status":"confirmed","outcome":"confirmed",
                "reason":"可信原文判定（不晋级）","passed":True}

    if project and snapshot.get("project") != project:
        raise CandidateExamError("候选项目与指定项目不一致")
    initial_inspection = _inspect_candidate(root, snapshot, initial_source)
    if not initial_inspection["ok"]:
        outcome = "manual_review"
        reason = initial_inspection["reason"]
        audit = _audit([], None)
    else:
        outcome, reason, audit = _conduct_exam(
            snapshot,
            initial_inspection["source_text"],
            completion if completion is not None else complete_json,
        )
    return _save_receipt(
        root, snapshot, initial_source, initial_inspection, outcome, reason, audit,
    )
