"""Local, redacted observation log; queued state is reported separately."""
import hashlib
import json
import os
import re
import sqlite3
import stat
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=8))
AGENTS = frozenset("antigravity codex claude cursor dsh openclaw tb feishu".split())
OUTCOMES = frozenset(
    "observed archived no_new unavailable error skipped extracted pending partial not_configured "
    "unsupported skipped_policy skipped_retry skipped_no_model skipped_scope skipped_evaluation "
    "skipped_lease failed ok complete no_fact staged passed not_run not_admitted direct_written fallback no_match approved unknown".split()
)
BACKENDS = frozenset("model local native llm tb heuristic manual retrieval_regression".split())
NAMES = {kind: f"{kind}-observations.jsonl" for kind in ("ingest", "distill", "prepare", "exam", "admit", "query", "submit")}


def _choice(v, known):
    return v if isinstance(v, str) and v in known else "unknown"


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return ""
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return ""


def _project(value):
    if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", value):
        if not re.search(r"token|password|secret|credential|api[_-]?key|^sk[_-]|^gh[pousr]_", value):
            return value
    return ""


def _count(value):
    return min(max(value, 0), 1000000000) if type(value) is int else 0


def _folder(repo):
    folder = Path(repo) / ".amem"
    if folder.is_symlink():
        raise OSError("unsafe log directory")
    return folder


_REASONS = frozenset("""
invalid_json invalid_facts_array invalid_fact invalid_summary invalid_evidence
invalid_keywords quote_not_found missing_literal unsupported_direction low_cjk_overlap
timeout transport evidence_rejected source_changed other
""".split())


def distill_reasons(error=None, rejected=()):
    """Only fixed categories may leave the extraction process."""
    codes = {item.get("reason") for item in rejected if isinstance(item, dict)}
    if error is not None:
        detail = str(error).lower()
        if "timeout" in detail or "timed out" in detail or "超时" in detail:
            codes.add("timeout")
        elif "jsondecodeerror" in detail or "json 对象" in detail:
            codes.add("invalid_json")
        elif "原文校验" in detail:
            if not codes:
                codes.add("evidence_rejected")
        elif "源文件已变化" in detail:
            codes.add("source_changed")
        elif "模型请求" in detail or "tb 任务" in detail:
            codes.add("transport")
        else:
            codes.add("other")
    return sorted({code if code in _REASONS else "other" for code in codes})


def record_event(repo, kind, *, agent="", project="", source="", source_day="",
                 backend="", outcome="", count=0, reasons=()):
    """Best-effort append. Inputs are labels, not a channel for arbitrary errors."""
    if not isinstance(kind, str) or kind not in NAMES:
        return False
    try:
        folder = _folder(repo)
        folder.mkdir(mode=0o700, exist_ok=True)
        source_id = hashlib.sha256(source.encode()).hexdigest() if isinstance(source, str) and source else ""
        row = dict(at=datetime.now(TZ).isoformat(timespec="seconds"), kind=kind,
                   agent=_choice(agent, AGENTS), project=_project(project), source_id=source_id,
                   source_day=_day(source_day), backend=_choice(backend, BACKENDS),
                   outcome=_choice(outcome, OUTCOMES), count=_count(count))
        if kind == "distill" and reasons:
            row["reasons"] = sorted(_REASONS.intersection(reasons))
        line = (json.dumps(row, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
        fd = os.open(folder / NAMES[kind], os.O_CREAT | os.O_APPEND | os.O_WRONLY |
                     os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            s = os.fstat(fd)
            if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
                return False
            os.fchmod(fd, 0o600)
            return os.write(fd, line) == len(line)
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError):
        return False


def _observations(repo, kind):
    try:
        fd = os.open(_folder(repo) / NAMES[kind], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                return
            for line in stream:
                if len(line) > 2048 or not line.endswith(b"\n"):
                    continue
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict) or row.get("kind") != kind:
                        continue
                    ts = datetime.fromisoformat(row["at"])
                    if ts.tzinfo is None:
                        continue
                except (ValueError, TypeError, KeyError, OverflowError):
                    continue
                yield ts.astimezone(TZ).date().isoformat(), row
    except (OSError, TypeError):
        return


def ingest_agent_map(repo):
    """Match successful local ingest receipts to later stages by hashed path."""
    mapping = {}
    for _, row in _observations(repo, "ingest"):
        source_id = row.get("source_id")
        agent = _choice(row.get("agent"), AGENTS)
        if (isinstance(source_id, str) and re.fullmatch(r"[0-9a-f]{64}", source_id)
                and agent != "unknown" and row.get("outcome") in ("pending", "no_new") ):
            mapping[source_id] = agent
    return mapping


def _queue(repo):
    try:
        p = _folder(repo) / "knowledge.sqlite3"
        if p.is_symlink():
            raise OSError("unsafe database path")
        with sqlite3.connect(p.absolute().as_uri() + "?mode=ro", uri=True, timeout=.5) as conn:
            rows = conn.execute("SELECT source_day, count(*) FROM source WHERE state='pending' GROUP BY source_day")
            counts = Counter()
            for day, count in rows:
                counts[_day(day) or "unknown"] += count
            return {"status": "available", "pending_by_source_day": dict(counts)}
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return {"status": "unavailable", "pending_by_source_day": {}}


def pipeline_report(repo, since="", expected_agents=()):
    """Summarize logged observations, never infer ingest failure from absence."""
    expected = sorted({a for a in expected_agents if isinstance(a, str) and a in AGENTS})
    if since and not _day(since):
        raise ValueError("since must be YYYY-MM-DD")
    observations = {}
    for kind in NAMES:
        for day, row in _observations(repo, kind):
            if since and day < since:
                continue
            item = observations.setdefault(day, {stage: {} for stage in NAMES})
            bucket = item[kind].setdefault(_choice(row.get("agent"), AGENTS), {})
            outcome = _choice(row.get("outcome"), OUTCOMES)
            entry = bucket.setdefault(outcome, {"events": 0, "count": 0})
            entry["events"] += 1
            entry["count"] += _count(row.get("count"))
            if kind == "distill" and isinstance(row.get("reasons"), list):
                totals = item.setdefault("distill_reasons", {})
                for reason in {r for r in row["reasons"] if isinstance(r, str) and r in _REASONS}:
                    totals[reason] = totals.get(reason, 0) + 1
            if kind == "distill" and _day(row.get("source_day")):
                src_day = _day(row["source_day"])
                source_counts = item.setdefault("distill_by_source_day", {}).setdefault(src_day, {})
                source_counts[outcome] = source_counts.get(outcome, 0) + 1
    if expected:
        today = datetime.now(TZ).date()
        start = max(date.fromisoformat(since) if since else today, today - timedelta(days=89))
        for offset in range(max(0, (today - start).days + 1)):
            day = (start + timedelta(days=offset)).isoformat()
            observations.setdefault(day, {stage: {} for stage in NAMES})
    for item in observations.values():
        item["events"] = {stage: sum(e["events"] for bucket in item[stage].values() for e in bucket.values()) for stage in NAMES}
    if expected:
        for item in observations.values():
            item["expected_not_observed"] = sorted(set(expected) - item["ingest"].keys())
    return {"timezone": "UTC+08:00", "since": since, "expected_agents": expected,
            "observations": dict(sorted(observations.items())), "queue_snapshot": _queue(repo),
            "absence_is_not_failure": True}
