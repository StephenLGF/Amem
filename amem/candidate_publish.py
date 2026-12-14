"""Explicit, transaction-checked promotion of one examined candidate.

Nothing in the extractor calls this module. A local human operation must invoke
``promote_candidate`` itself; exam receipts, consistency screening and source
bindings are rechecked under the same SQLite write transaction. The generated
Markdown projection is synchronized while holding the repository write lock and
is restored if the database commit fails.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from datetime import datetime
from pathlib import Path

from amem.candidate_exam import EXAM_RULES_VERSION, valid_receipt
from amem.candidate_stage import AWAITING_EXAM, ensure_publication_schema
from amem.knowledge import (
    _fact_projection_path,
    _fact_projection_text,
    _index,
    _is_working_material,
    _optional_conflicts,
)
from amem.redact import redact_text
from amem.store import _RepoLock, atomic_write_text

PUBLISHED_STATUSES = frozenset({"promoted", "admitted"})
PUBLICATION_AUDIT_SCHEMA = 1
_MAX_PROJECTION_BYTES = 16 * 1024 * 1024


class CandidatePublishError(ValueError):
    """An invalid explicit publication request."""


class _ChangeRejected(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest() if value else ""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _dict(row: object) -> dict:
    if isinstance(row, dict):
        return dict(row)
    return {key: row[key] for key in row.keys()}  # type: ignore[index]


def _candidate(db: sqlite3.Connection, candidate_id: str) -> dict | None:
    row = db.execute("SELECT * FROM prepared_candidate WHERE id=?", (candidate_id,)).fetchone()
    return _dict(row) if row is not None else None


def _publication(db: sqlite3.Connection, candidate_id: str) -> dict | None:
    row = db.execute(
        "SELECT * FROM candidate_publication WHERE candidate_id=?", (candidate_id,)
    ).fetchone()
    return _dict(row) if row is not None else None


def _fact(db: sqlite3.Connection, fact_id: object) -> dict | None:
    row = db.execute(
        "SELECT id,path,summary,keywords,evidence FROM fact WHERE id=?", (fact_id,)
    ).fetchone()
    return _dict(row) if row is not None else None


def _source(db: sqlite3.Connection, path: object) -> dict | None:
    row = db.execute("SELECT * FROM source WHERE path=?", (path,)).fetchone()
    return _dict(row) if row is not None else None


def _fact_hash(fact: dict) -> str:
    fields = {key: fact.get(key) for key in ("path", "summary", "keywords", "evidence")}
    return hashlib.sha256(_json(fields).encode("utf-8")).hexdigest()


def _projection(repo: Path, source_path: str) -> tuple[Path, str]:
    output = _fact_projection_path(repo, source_path)
    root = repo.resolve()
    expected_parent = root / "knowledge" / "extracted"
    try:
        if output.parent.resolve() != expected_parent or output.is_symlink():
            raise _ChangeRejected("managed_note_unsafe")
        relative = output.relative_to(root).as_posix()
    except (OSError, ValueError, RuntimeError) as exc:
        raise _ChangeRejected("managed_note_unsafe") from exc
    return output, relative


def _read_note(path: Path) -> bytes | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _ChangeRejected("managed_note_unreadable") from exc
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise _ChangeRejected("managed_note_unsafe")
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_PROJECTION_BYTES + 1)
    except OSError as exc:
        raise _ChangeRejected("managed_note_unreadable") from exc
    if len(data) > _MAX_PROJECTION_BYTES:
        raise _ChangeRejected("managed_note_too_large")
    return data


def _note_matches(path: Path, expected: str | None) -> bool:
    data = _read_note(path)
    return data == (expected.encode("utf-8") if expected is not None else None)


def _apply_note(path: Path, before: str | None, after: str | None, journal: list) -> None:
    before_bytes = before.encode("utf-8") if before is not None else None
    after_bytes = after.encode("utf-8") if after is not None else None
    # Journaled before the operation because an unusual filesystem error can be
    # raised just after an atomic replace. Restoration accepts either state.
    journal.append({"path": path, "before": before_bytes, "after": after_bytes})
    if after is None:
        path.unlink()
    else:
        atomic_write_text(path, after)
    if not _note_matches(path, after):
        raise _ChangeRejected("managed_note_writeback_mismatch")


def _restore_notes(journal: list) -> list[str]:
    failed = []
    for entry in reversed(journal):
        path = entry["path"]
        before, after = entry["before"], entry["after"]
        try:
            # Do not overwrite an unrelated edit made outside the repository lock.
            if not ((_read_note(path) == after) or (_read_note(path) == before)):
                failed.append(str(path))
                continue
            if _read_note(path) == before:
                continue
            if before is None:
                path.unlink()
            else:
                atomic_write_text(path, before.decode("utf-8"))
        except (OSError, UnicodeError, _ChangeRejected):
            failed.append(str(path))
    return failed


def _note_snapshot(db: sqlite3.Connection, source_path: str) -> dict:
    paths = {row[0] for row in db.execute("SELECT DISTINCT path FROM fact")}
    paths.add(source_path)
    return {path: _fact_projection_text(db, path) for path in sorted(paths)}


def _sync_notes(
    db: sqlite3.Connection,
    repo: Path,
    before: dict,
    journal: list,
) -> list[dict]:
    changes = []
    for source_path in sorted(before):
        previous = before[source_path]
        current = _fact_projection_text(db, source_path)
        if current == previous:
            continue
        output, relative = _projection(repo, source_path)
        # A manually edited/missing/symlinked generated note is not a permission
        # to overwrite or remove it. Database changes will roll back as well.
        if not _note_matches(output, previous):
            raise _ChangeRejected("managed_note_changed")
        _apply_note(output, previous, current, journal)
        changes.append({
            "note_path": relative,
            "before_sha256": _sha256(previous.encode("utf-8") if previous is not None else b""),
            "after_sha256": _sha256(current.encode("utf-8") if current is not None else b""),
        })
    return changes


def _review_cases(db: sqlite3.Connection, source: dict, fact: dict) -> list[dict]:
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_review'"
    ).fetchone():
        return []
    proposed = json.dumps(
        {key: fact[key] for key in ("summary", "keywords", "evidence")},
        ensure_ascii=False, sort_keys=True,
    )
    return [_dict(row) for row in db.execute(
        """SELECT id,state FROM fact_review
           WHERE path=? AND fingerprint=? AND project=? AND proposed=? ORDER BY id""",
        (source["path"], source["fingerprint"], source["project"], proposed),
    )]


def _binding_matches(
    db: sqlite3.Connection,
    candidate: dict,
    receipt: dict,
    publication: dict,
    fact: dict | None,
) -> bool:
    source = _source(db, publication.get("source_path"))
    return bool(
        fact is not None
        and source is not None
        and source.get("state") == "extracted"
        and candidate.get("status") in PUBLISHED_STATUSES
        and candidate.get("source_path") == publication.get("source_path")
        and candidate.get("project") == publication.get("project")
        and publication.get("content_sha256") == receipt.get("content_sha256")
        and publication.get("source_fingerprint") == receipt.get("source_fingerprint")
        == candidate.get("fingerprint")
        and publication.get("rules_version") == receipt.get("rules_version") == EXAM_RULES_VERSION
        and fact.get("path") == publication.get("source_path")
        and _fact_hash(fact) == publication.get("fact_sha256")
    )


def _record_audit(
    db: sqlite3.Connection,
    *,
    candidate_id: str,
    fact_id: int,
    receipt_id: int,
    action: str,
    reason: str,
    operator: str,
    note_path: str,
    projection_sync: list,
    publication: dict,
) -> int:
    created_at = _now()
    audit = {
        "schema_version": PUBLICATION_AUDIT_SCHEMA,
        "candidate_id": candidate_id,
        "fact_id": fact_id,
        "receipt_id": receipt_id,
        "action": action,
        "operator": redact_text(operator)[:120],
        "reason": redact_text(reason)[:300],
        "content_sha256": publication["content_sha256"],
        "source_fingerprint": publication["source_fingerprint"],
        "rules_version": publication["rules_version"],
        "fact_sha256": publication["fact_sha256"],
        "projection_sync": projection_sync,
    }
    cursor = db.execute(
        """INSERT INTO candidate_publication_audit
           (candidate_id,fact_id,receipt_id,action,reason,note_path,audit_json,created_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (candidate_id, fact_id, receipt_id, action, redact_text(reason)[:300],
         note_path, _json(audit), created_at),
    )
    return int(cursor.lastrowid)


def _promote(
    db: sqlite3.Connection,
    repo: Path,
    candidate_id: str,
    operator: str,
    outcome: dict,
    journal: list,
) -> dict:
    candidate = _candidate(db, candidate_id)
    if candidate is None:
        raise CandidatePublishError("候选不存在")
    outcome.update(candidate_status=candidate["status"], source=candidate["source_path"])
    publication = _publication(db, candidate_id)
    # This performs the latest-receipt, content/project/source/evidence/rules
    # checks again after BEGIN IMMEDIATE. No caller-provided verdict is accepted.
    receipt = valid_receipt(db, candidate, repo=repo)
    latest = db.execute(
        "SELECT id,outcome FROM candidate_exam_receipt WHERE candidate_id=? ORDER BY id DESC LIMIT 1",
        (candidate_id,),
    ).fetchone() if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='candidate_exam_receipt'"
    ).fetchone() else None
    outcome.update(
        latest_receipt_id=latest["id"] if latest is not None else None,
        latest_outcome=latest["outcome"] if latest is not None else None,
    )
    if publication is not None and publication["state"] == "published":
        fact = _fact(db, publication["fact_id"])
        outcome.update(fact_id=publication["fact_id"], receipt_id=publication["receipt_id"],
                       note_path=publication["note_path"])
        if receipt is None:
            outcome.update(reason="latest_exam_not_valid", already_published=True,
                           withdrawal_required=True)
            return outcome
        if not _binding_matches(db, candidate, receipt, publication, fact):
            outcome.update(reason="publication_binding_mismatch", already_published=True)
            return outcome
        output, _ = _projection(repo, publication["source_path"])
        if not _note_matches(output, _fact_projection_text(db, publication["source_path"])):
            outcome.update(reason="managed_note_changed", already_published=True)
            return outcome
        outcome.update(promoted=True, idempotent=True, reason="already_published",
                       candidate_status=candidate["status"])
        return outcome
    if candidate["status"] != AWAITING_EXAM:
        outcome["reason"] = ("publication_binding_missing" if candidate["status"] in PUBLISHED_STATUSES
                             else "candidate_status_requires_manual_review")
        return outcome
    if receipt is None:
        outcome["reason"] = "latest_exam_not_valid"
        return outcome
    if _is_working_material(candidate["source_path"], repo):
        outcome["reason"] = "working_material_requires_manual_review"
        return outcome
    source = _source(db, candidate["source_path"])
    # valid_receipt above already checked this row and the actual file. Keep an
    # explicit reference here for conflict screening and the conditional update.
    if source is None:
        outcome["reason"] = "current_source_missing"
        return outcome
    fact_data = {key: candidate[key] for key in ("summary", "keywords", "evidence")}
    for existing in db.execute(
        "SELECT id,path,summary,keywords,evidence FROM fact WHERE path=?", (source["path"],)
    ):
        if existing["summary"].casefold() == candidate["summary"].casefold():
            outcome.update(reason="duplicate_requires_manual_review", fact_id=existing["id"])
            return outcome

    before_notes = _note_snapshot(db, source["path"])
    conflicts = _optional_conflicts()
    if conflicts is not None and not conflicts.screen(db, source, fact_data):
        cases = _review_cases(db, source, fact_data)
        pending = [case for case in cases if case["state"] in {"candidate", "human", "new"}]
        outcome.update(
            reason="pending_consistency_review" if pending else "consistency_rejected",
            review_case_ids=[case["id"] for case in cases],
            review_states={case["id"]: case["state"] for case in cases},
        )
        # The pending consistency case is durable; no fact/source/candidate/note
        # promotion writes have occurred, so it is safe to commit this audit.
        return outcome

    # A resolved legacy consistency case may retire an old fact. Never leave a
    # promoted candidate binding pointing at a row retired as a side effect.
    orphan = db.execute(
        """SELECT p.candidate_id FROM candidate_publication AS p
           LEFT JOIN fact AS f ON f.id=p.fact_id
           WHERE p.state='published' AND f.id IS NULL LIMIT 1"""
    ).fetchone()
    if orphan is not None:
        raise _ChangeRejected("candidate_withdrawal_required")
    if db.execute(
        "UPDATE prepared_candidate SET status='promoted' WHERE id=? AND status=?",
        (candidate_id, AWAITING_EXAM),
    ).rowcount != 1:
        raise _ChangeRejected("candidate_changed_during_publish")
    if db.execute(
        """UPDATE source SET state='extracted'
           WHERE path=? AND fingerprint=? AND project=? AND state IN ('awaiting_exam','extracted')""",
        (source["path"], candidate["fingerprint"], candidate["project"]),
    ).rowcount != 1:
        raise _ChangeRejected("source_changed_during_publish")
    saved = db.execute(
        "INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
        (source["path"], fact_data["summary"], fact_data["keywords"], fact_data["evidence"]),
    )
    fact_id = int(saved.lastrowid)
    fact = _fact(db, fact_id)
    if fact is None:
        raise _ChangeRejected("formal_writeback_missing")
    timestamp = _now()
    values = {
        "candidate_id": candidate_id,
        "fact_id": fact_id,
        "receipt_id": int(receipt["id"]),
        "source_path": source["path"],
        "project": candidate["project"],
        "content_sha256": receipt["content_sha256"],
        "source_fingerprint": candidate["fingerprint"],
        "rules_version": receipt["rules_version"],
        "fact_sha256": _fact_hash(fact),
        "note_path": "",
        "state": "published",
        "created_at": publication["created_at"] if publication is not None else timestamp,
        "updated_at": timestamp,
    }
    _, note_path = _projection(repo, source["path"])
    values["note_path"] = note_path
    columns = tuple(values)
    if publication is None:
        db.execute(
            "INSERT INTO candidate_publication (" + ",".join(columns) + ") VALUES("
            + ",".join("?" for _ in columns) + ")",
            tuple(values[key] for key in columns),
        )
    else:
        assignments = ",".join(key + "=?" for key in columns if key != "candidate_id")
        db.execute(
            "UPDATE candidate_publication SET " + assignments + " WHERE candidate_id=?",
            tuple(values[key] for key in columns if key != "candidate_id") + (candidate_id,),
        )
    projection_sync = _sync_notes(db, repo, before_notes, journal)
    # Close the filesystem side of the race as well: a source edit after the
    # first inspection must roll back both the database and generated notes.
    current = _candidate(db, candidate_id)
    if current is None or valid_receipt(db, current, repo=repo) is None:
        raise _ChangeRejected("writeback_recheck_failed")
    audit_id = _record_audit(
        db, candidate_id=candidate_id, fact_id=fact_id, receipt_id=int(receipt["id"]),
        action="promoted", reason="manual_promotion", operator=operator,
        note_path=note_path, projection_sync=projection_sync, publication=values,
    )
    indexed = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_fts'"
    ).fetchone()
    fts_indexed = bool(indexed and db.execute(
        "SELECT 1 FROM fact_fts WHERE rowid=?", (fact_id,)
    ).fetchone())
    outcome.update(
        promoted=True, candidate_status="promoted", source_state="extracted",
        fact_id=fact_id, receipt_id=int(receipt["id"]), note_path=note_path,
        audit_id=audit_id, formal_written=True, fts_indexed=fts_indexed,
        reason="published", projection_sync=projection_sync,
    )
    return outcome


def _revoke(
    db: sqlite3.Connection,
    repo: Path,
    candidate_id: str,
    operator: str,
    reason: str,
    outcome: dict,
    journal: list,
) -> dict:
    candidate = _candidate(db, candidate_id)
    if candidate is None:
        raise CandidatePublishError("候选不存在")
    outcome.update(candidate_status=candidate["status"], source=candidate["source_path"])
    publication = _publication(db, candidate_id)
    if publication is None:
        outcome["reason"] = "not_published"
        return outcome
    outcome.update(fact_id=publication["fact_id"], receipt_id=publication["receipt_id"],
                   note_path=publication["note_path"], source=publication["source_path"])
    if publication["state"] == "revoked":
        if candidate["status"] != AWAITING_EXAM:
            outcome["reason"] = "publication_binding_mismatch"
        else:
            outcome.update(revoked=True, idempotent=True, reason="already_revoked")
        return outcome
    fact = _fact(db, publication["fact_id"])
    if (candidate["status"] not in PUBLISHED_STATUSES or fact is None
            or fact["path"] != publication["source_path"]
            or _fact_hash(fact) != publication["fact_sha256"]):
        outcome["reason"] = "publication_binding_mismatch"
        return outcome

    before_notes = _note_snapshot(db, publication["source_path"])
    if db.execute(
        "UPDATE prepared_candidate SET status=? WHERE id=? AND status IN ('promoted','admitted')",
        (AWAITING_EXAM, candidate_id),
    ).rowcount != 1:
        raise _ChangeRejected("candidate_changed_during_withdrawal")
    deleted = db.execute(
        """DELETE FROM fact WHERE id=? AND path=? AND summary=? AND keywords=? AND evidence=?""",
        (fact["id"], fact["path"], fact["summary"], fact["keywords"], fact["evidence"]),
    ).rowcount
    if deleted != 1:
        raise _ChangeRejected("fact_changed_during_withdrawal")
    db.execute(
        "UPDATE candidate_publication SET state='revoked',updated_at=? WHERE candidate_id=? AND state='published'",
        (_now(), candidate_id),
    )
    projection_sync = _sync_notes(db, repo, before_notes, journal)
    audit_id = _record_audit(
        db, candidate_id=candidate_id, fact_id=int(fact["id"]),
        receipt_id=int(publication["receipt_id"]), action="revoked", reason=reason,
        operator=operator, note_path=publication["note_path"],
        projection_sync=projection_sync, publication=publication,
    )
    outcome.update(
        revoked=True, candidate_status=AWAITING_EXAM, fact_deleted=True,
        audit_id=audit_id, reason="revoked", projection_sync=projection_sync,
    )
    return outcome


def _request(repo: Path, candidate_id: str, project: str, operator: str, reason: str) -> Path:
    if not isinstance(candidate_id, str) or not candidate_id.strip() or candidate_id != candidate_id.strip():
        raise CandidatePublishError("candidate_id 必须是非空字符串")
    if not isinstance(project, str):
        raise CandidatePublishError("project 必须是字符串")
    if not isinstance(operator, str) or not isinstance(reason, str) or len(reason) > 300:
        raise CandidatePublishError("operator/reason 参数无效")
    root = Path(repo).expanduser().resolve()
    if not root.is_dir() or not (root / ".amem" / "knowledge.sqlite3").is_file():
        raise CandidatePublishError("未找到预备候选 SQLite 索引")
    return root


def _execute(repo: Path, candidate_id: str, project: str, operator: str, reason: str, action: str) -> dict:
    root = _request(repo, candidate_id, project, operator, reason)
    outcome = {
        "candidate_id": candidate_id,
        "promoted": False,
        "revoked": False,
        "formal_written": False,
        "fact_deleted": False,
        "idempotent": False,
        "reason": "",
    }
    with _RepoLock(root):
        journal = []
        try:
            with _index(root) as db:
                ensure_publication_schema(db)
                db.execute("BEGIN IMMEDIATE")
                candidate = _candidate(db, candidate_id)
                if candidate is None:
                    raise CandidatePublishError("候选不存在")
                if project and candidate["project"] != project:
                    raise CandidatePublishError("候选项目与指定项目不一致")
                if action == "promoted":
                    return _promote(db, root, candidate_id, operator, outcome, journal)
                return _revoke(db, root, candidate_id, operator, reason, outcome, journal)
        except _ChangeRejected as exc:
            failed = _restore_notes(journal)
            outcome["reason"] = exc.reason
            if failed:
                outcome["rollback_recovery"] = "projection_restore_failed"
            return outcome
        except (OSError, sqlite3.Error) as exc:
            failed = _restore_notes(journal)
            outcome["reason"] = "publication_rollback" if action == "promoted" else "withdrawal_rollback"
            outcome["error"] = type(exc).__name__
            if failed:
                outcome["rollback_recovery"] = "projection_restore_failed"
            return outcome
        except BaseException:
            _restore_notes(journal)
            raise


def promote_candidate(
    repo: Path,
    candidate_id: str,
    *,
    project: str = "",
    operator: str = "local-human",
) -> dict:
    """Promote one candidate only after its latest valid exam passes.

    This function is never called by extraction or search. ``operator`` is only
    local audit metadata and carries no authorization or verdict semantics.
    """
    return _execute(repo, candidate_id, project, operator, "manual_promotion", "promoted")


def revoke_candidate_fact(
    repo: Path,
    candidate_id: str,
    *,
    project: str = "",
    operator: str = "local-human",
    reason: str = "reexam_withdrawal",
) -> dict:
    """Delete only the promoted fact bound to ``candidate_id`` and audit it.

    Intended before a re-exam or after a newer failed exam. It does not require
    a passing receipt, does not retire sibling facts, and never edits curated or
    manually changed notes. Repeating a completed withdrawal is a no-op.
    """
    return _execute(repo, candidate_id, project, operator, reason, "revoked")
