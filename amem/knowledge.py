"""Durable extraction queue, keyword index, and evidence-grounded knowledge notes."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from itertools import islice
from pathlib import Path

from amem.daily_summary import summarize_daily
from amem.llm import ModelError, complete_json, model_configured
from amem.redact import redact_text
from amem.store import DAILY_LEARNING, DAILY_READING, atomic_write_text, project_slug, search_memory

CHUNK_SIZE = 12_000
RETRY_CHUNK_SIZE = 3_000
STATE_SQL = """
CREATE TABLE IF NOT EXISTS source (
    path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, project TEXT NOT NULL,
    source_day TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS maintenance_history (
    day TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS fact (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL, summary TEXT NOT NULL,
    keywords TEXT NOT NULL, evidence TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS fact_source ON fact(path);
CREATE TABLE IF NOT EXISTS retrieval_hint (
    project TEXT NOT NULL, alias TEXT NOT NULL, query TEXT NOT NULL,
    scope TEXT NOT NULL, source TEXT NOT NULL,
    PRIMARY KEY (project, alias)
);
"""

FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS fact_fts USING fts5(
    summary, keywords, tokenize='trigram', content='fact', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS fact_insert AFTER INSERT ON fact BEGIN
    INSERT INTO fact_fts(rowid,summary,keywords) VALUES(new.id,new.summary,new.keywords);
END;
CREATE TRIGGER IF NOT EXISTS fact_delete AFTER DELETE ON fact BEGIN
    INSERT INTO fact_fts(fact_fts,rowid,summary,keywords) VALUES('delete',old.id,old.summary,old.keywords);
END;
"""



@contextmanager
def _index(repo: Path):
    directory = repo / ".amem"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not (directory / ".gitignore").exists():
        atomic_write_text(directory / ".gitignore", "*\n")
    connection = sqlite3.connect(directory / "knowledge.sqlite3", timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript(STATE_SQL)
        if not any(row["name"] == "source_day" for row in connection.execute("PRAGMA table_info(source)")):
            connection.execute("BEGIN IMMEDIATE")
            if not any(row["name"] == "source_day" for row in connection.execute("PRAGMA table_info(source)")):
                connection.execute("ALTER TABLE source ADD COLUMN source_day TEXT NOT NULL DEFAULT ''")
                paths = connection.execute("SELECT path FROM source").fetchall()
                connection.executemany("UPDATE source SET source_day=? WHERE path=?", [
                    (_source_day(repo, row["path"]), row["path"]) for row in paths
                ])
            connection.commit()
        indexed = connection.execute("SELECT 1 FROM sqlite_master WHERE name='fact_fts'").fetchone()
        try:
            connection.executescript(FTS_SQL)
            if not indexed:
                connection.execute("INSERT INTO fact_fts(fact_fts) VALUES('rebuild')")
        except sqlite3.OperationalError as exc:
            if "no such tokenizer" not in str(exc) and "no such module" not in str(exc):
                raise
        connection.commit()
        yield connection
        connection.commit()
    finally:
        connection.close()


def _note_identity(path: str) -> str:
    match = re.fullmatch(r"(history/[^/]+)/\d{4}-\d{2}-\d{2}-(.+)\.md", path)
    return f"{match[1]}/{match[2]}" if match else path


def _source_day(repo: Path, relative: str) -> str:
    dated = re.match(r"history/[^/]+/(\d{4}-\d{2}-\d{2})-", relative)
    if dated:
        return dated[1]
    compact = re.match(r"tasks/(?:tb-|artifacts/pl-)(\d{4})(\d{2})(\d{2})-", relative)
    if compact:
        return "-".join(compact.groups())
    try:
        return datetime.fromtimestamp((repo / relative).stat().st_mtime).date().isoformat()
    except FileNotFoundError:
        return ""


def queue_sources(
    repo: Path, paths: list[tuple[Path, str] | tuple[Path, str, str]],
) -> int:
    rows = []
    for path, project, *day in paths:
        if not path.is_file():
            continue
        relative = path.resolve().relative_to(repo.resolve()).as_posix()
        fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
        source_day = day[0] if day else _source_day(repo, relative)
        rows.append((relative, fingerprint, project, source_day))
    if not rows:
        return 0
    with _index(repo) as db:
        db.execute("BEGIN IMMEDIATE")
        registered = {_note_identity(row[0]): row[0] for row in db.execute("SELECT path FROM source ORDER BY path")}
        current = {}
        for row in sorted(rows):
            current[_note_identity(row[0])] = row
        accepted = []
        for identity, row in current.items():
            previous = registered.get(identity)
            if previous and previous > row[0]:
                continue
            if previous and previous != row[0]:
                db.execute("DELETE FROM fact WHERE path=?", (previous,))
                db.execute("DELETE FROM source WHERE path=?", (previous,))
            accepted.append(row)
        result = db.executemany("""
            INSERT INTO source(path,fingerprint,project,source_day) VALUES(?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET fingerprint=excluded.fingerprint,
                project=excluded.project,source_day=excluded.source_day,
                state=CASE WHEN source.fingerprint<>excluded.fingerprint OR source.project<>excluded.project
                           THEN 'pending' ELSE source.state END,
                attempts=CASE WHEN source.fingerprint<>excluded.fingerprint OR source.project<>excluded.project
                              THEN 0 ELSE source.attempts END
            WHERE source.fingerprint<>excluded.fingerprint OR source.project<>excluded.project
                OR source.source_day<>excluded.source_day
        """, accepted)
        return result.rowcount


def ingest_file(path: Path, project: str, repo: Path) -> dict:
    path = path.expanduser().resolve(strict=True)
    original = path.read_text(encoding="utf-8")
    if not original.strip():
        raise ValueError("输入文件为空")
    safe_text = redact_text(original)
    slug = hashlib.sha256(str(path).encode()).hexdigest()[:16]
    output = repo / "sessions" / "inputs" / f"{slug}.md"
    atomic_write_text(output, f"# {redact_text(path.name)}\n\n{safe_text.rstrip()}\n")
    changed = queue_sources(repo, [(output, project_slug(project))])
    return {"path": str(output), "state": "pending" if changed else "unchanged"}


def _chunks(text: str, size: int = CHUNK_SIZE):
    while len(text) > size:
        end = text.rfind("\n", 0, size)
        if end < size // 2:
            end = size
        yield text[:end]
        text = text[end:]
    if text:
        yield text


def _extract(text: str, *, completion=None, chunk_size: int = CHUNK_SIZE) -> list[dict]:
    result = {}
    completion = completion or complete_json
    for chunk in _chunks(text, chunk_size):
        payload = completion(
            '把资料提炼成可复用事实。返回 {"facts":[{"summary":"独立成立的结论",'
            '"keywords":["功能名","对象","同义词"],"evidence":"从资料逐字复制的支持原句"}]}。'
            '区分计划、完成、合并、部署请求和部署结果。evidence 优先摘录能支撑结论的连续短句或短语，'
            '保留原字、符号和空格，不拼接不相邻的片段。缺少可引用结论时返回空数组。',
            {"source": chunk},
        )
        facts = payload.get("facts")
        if not isinstance(facts, list) or len(facts) > 30:
            raise ModelError("提炼响应缺少有效的 facts 数组")
        for fact in facts:
            if not isinstance(fact, dict):
                raise ModelError("知识条目结构无效")
            summary = fact.get("summary")
            evidence = fact.get("evidence")
            keywords = fact.get("keywords")
            if (not isinstance(summary, str) or not summary.strip() or len(summary) > 600
                    or not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 900
                    or evidence.strip() not in chunk or not isinstance(keywords, list)
                    or not keywords or len(keywords) > 16
                    or any(not isinstance(item, str) or not item.strip() or len(item) > 60 for item in keywords)):
                raise ModelError("知识条目缺少可在原文核验的摘录或关键词")
            summary = redact_text(" ".join(summary.split()))
            result[summary.casefold()] = {
                "summary": summary, "keywords": redact_text(" ".join(keywords)),
                "evidence": redact_text(evidence.strip()),
            }
    return list(result.values())


def _source_results(repo: Path, rows: list[sqlite3.Row], completion, concurrency: int):
    def extract(row):
        try:
            data = (repo / row["path"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != row["fingerprint"]:
                raise ModelError("源文件已变化，等待重新登记后提炼")
            text = redact_text(data.decode("utf-8"))
            if completion:
                chunk_size = RETRY_CHUNK_SIZE if row["attempts"] else CHUNK_SIZE
                return row, _extract(text, completion=completion, chunk_size=chunk_size), None
            return row, _extract(text), None
        except (ModelError, OSError, UnicodeError) as exc:
            return row, [], exc

    if concurrency == 1 or len(rows) < 2:
        yield from map(extract, rows)
        return
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for future in as_completed([pool.submit(extract, row) for row in rows]):
            yield future.result()


def distill(repo: Path, limit: int | None = 3, project: str = "", *,
            oldest: bool = False, include_details: bool = False,
            since: str = "", before: str = "", completion=None, concurrency: int = 1) -> dict:
    details: list[dict] = []
    if not model_configured():
        return {"mode": "fallback", "extracted": 0, "facts": details, **status(repo)}
    order = "ASC" if oldest else "DESC"
    with _index(repo) as db:
        rows = db.execute(
            f"""SELECT * FROM source WHERE state='pending' AND (?='' OR project=?)
                AND source_day>=? AND (?='' OR source_day<?)
                ORDER BY attempts,rowid {order} LIMIT ?""",
            (project, project, since, before, before, -1 if limit is None else limit),
        ).fetchall()
    completed = 0
    errors = []
    for row, facts, error in _source_results(repo, rows, completion, concurrency):
        source = repo / row["path"]
        try:
            if error is not None:
                raise error
            with _index(repo) as db:
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute("SELECT fingerprint,state FROM source WHERE path=?", (row["path"],)).fetchone()
                if not existing or existing["fingerprint"] != row["fingerprint"] or existing["state"] != "pending":
                    continue
                db.execute("DELETE FROM fact WHERE path=?", (row["path"],))
                db.executemany("INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)", [
                    (row["path"], fact["summary"], fact["keywords"], fact["evidence"]) for fact in facts
                ])
                db.execute("UPDATE source SET state='extracted' WHERE path=?", (row["path"],))
                output = repo / "knowledge" / "extracted" / (hashlib.sha256(_note_identity(row["path"]).encode()).hexdigest()[:16] + ".md")
                lines = [f"# {source.stem} · 提炼知识", "", f"来源：`{row['path']}`"]
                for fact in facts:
                    lines += ["", f"- {fact['summary']}", f"  - 关键词：{fact['keywords']}",
                              "  - 原文：" + " ".join(fact["evidence"].split())]
                atomic_write_text(output, "\n".join(lines) + "\n")
            completed += 1
            if include_details:
                details.extend({"source": row["path"], "project": row["project"], **fact} for fact in facts)
        except (ModelError, OSError, UnicodeError) as exc:
            with _index(repo) as db:
                db.execute("UPDATE source SET attempts=attempts+1 WHERE path=? AND fingerprint=?", (row["path"], row["fingerprint"]))
            errors.append({"source": row["path"], "error": str(exc)})
    report = {"mode": "llm", "extracted": completed, "errors": errors, **status(repo)}
    if include_details:
        report["facts"] = details
    return report


def status(repo: Path) -> dict:
    with _index(repo) as db:
        counts = dict(db.execute("SELECT state, COUNT(*) FROM source GROUP BY state"))
    return {"pending": counts.get("pending", 0), "ready": counts.get("extracted", 0)}


def maintenance_pending(repo: Path, since: str) -> tuple[int, int]:
    with _index(repo) as db:
        daily, historical = db.execute("""
            SELECT count(CASE WHEN source_day>=? THEN 1 END), count(CASE WHEN source_day<? THEN 1 END)
            FROM source WHERE state='pending'
        """, (since, since)).fetchone()
    return daily, historical


def claim_daily_history_attempt(repo: Path, day: str) -> bool:
    with _index(repo) as db:
        return db.execute("INSERT OR IGNORE INTO maintenance_history(day) VALUES(?)", (day,)).rowcount == 1


def queue_status(repo: Path, project: str, limit: int) -> dict:
    with _index(repo) as db:
        counts = dict(db.execute("SELECT state, COUNT(*) FROM source WHERE (?='' OR project=?) GROUP BY state", (project, project)))
        rows = db.execute(
            "SELECT path, project, state, attempts FROM source WHERE (?='' OR project=?) "
            "ORDER BY state='pending' DESC,rowid DESC LIMIT ?", (project, project, limit),
        )
        return {"pending": counts.get("pending", 0), "ready": counts.get("extracted", 0),
                "sources": [dict(row) for row in rows]}


def find_knowledge(repo: Path, keywords: str, project: str, limit: int) -> list[dict]:
    tokens = keywords.casefold().split()[:12]
    if not tokens:
        return []
    with _index(repo) as db:
        searchable = "fact.keywords || ' ' || fact.summary"
        predicates = ["source.state='extracted'", "(?='' OR source.project=?)"]
        arguments: list = [project, project]
        indexed = db.execute("SELECT 1 FROM sqlite_master WHERE name='fact_fts'").fetchone()
        index_terms = [term for term in tokens if len(term) >= 3]
        if indexed and index_terms:
            predicates.append("fact.id IN (SELECT rowid FROM fact_fts WHERE fact_fts MATCH ?)")
            arguments.append(" AND ".join('"' + token.replace('"', '""') + '"' for token in index_terms))
        for token in tokens:
            predicates.append(f"instr(lower({searchable}), ?) > 0")
            arguments.append(token)
        rows = db.execute(
            "SELECT fact.*, source.project FROM fact JOIN source USING(path) WHERE "
            + " AND ".join(predicates) + " ORDER BY fact.id DESC LIMIT ?",
            (*arguments, limit),
        )
        return [dict(row) for row in rows]


def _daily_question_date(query: str) -> date | None:
    match = re.fullmatch(
        r"(?:请问\s*)?(今天|昨天|前天|\d{4}-\d{2}-\d{2})\s*"
        r"(?:(?:我\s*)?(?:都\s*)?(?:做了|看了|学会了|完成了|交付了)(?:什么|哪些|些什么)(?:事|工作|东西)?"
        r"|(?:有)?(?:什么|哪些)(?:工作|进展|产出|交付物)|(?:工作)?日报)?[？?。！!\s]*",
        query.strip(),
    )
    if not match:
        return None
    day = match[1]
    offsets = {"今天": 0, "昨天": 1, "前天": 2}
    if day in offsets:
        return datetime.now().astimezone().date() - timedelta(days=offsets[day])
    try:
        return date.fromisoformat(day)
    except ValueError:
        return None


def _vault_note(repo: Path, source: str) -> Path | None:
    relative = Path(source)
    if relative.is_absolute() or relative.suffix != ".md" or any(part.startswith(".") for part in relative.parts):
        return None
    root = repo.resolve()
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    if candidate.suffix != ".md" or any(part.startswith(".") for part in candidate.relative_to(root).parts):
        return None
    return candidate


def _daily_evidence(repo: Path, day: str, *, compact: bool = False) -> list[dict]:
    source = f"daily/{day}.md"
    path = _vault_note(repo, source)
    if path is None:
        return []
    note = path.read_text(encoding="utf-8")
    primary = (
        "## 今日进展与里程碑", "## 交付物清单", "## 代码改动与提交统计", DAILY_READING, DAILY_LEARNING,
    )
    sections = {}
    overview, _, _ = note.partition("\n## 会话正文时间线")
    for section in re.split(r"(?m)(?=^## )", overview):
        heading, _, body = section.partition("\n")
        if body.strip():
            sections[heading] = body.strip()
    selected = [heading for heading in primary if heading in sections]
    if not selected and "## 人机对话与产物" in sections:
        selected = ["## 人机对话与产物"]
    evidence = []
    for heading in selected:
        body = sections[heading]
        if compact and heading == "## 代码改动与提交统计":
            body = "\n".join(
                line.partition(" · `")[0] if line.lstrip().startswith("- commit ") else line
                for line in body.splitlines()
            )
        if compact and heading == "## 今日进展与里程碑":
            body = "\n".join(line[:360] + "…" if len(line) > 360 else line for line in body.splitlines())
        if len(body) > 7000:
            body = body[:7000].rsplit("\n", 1)[0] + "\n…其余内容见日报原文。"
        evidence.append({"source": source, "text": f"{heading}\n{body}"})
    return evidence


def _search_evidence(repo: Path, terms: str, project: str, limit: int, scope: str = "all") -> list[dict]:
    evidence = []
    if scope in {"all", "memory"} and (repo / ".amem" / "knowledge.sqlite3").is_file():
        for row in find_knowledge(repo, terms, project, limit):
            evidence.append({"source": row["path"], "text": row["summary"], "quote": row["evidence"]})
    raw = search_memory(query=terms, workspace=project, scope=scope, limit=limit, memory_repo=repo)["entries"]
    for row in raw:
        source = row.get("note_path") or row.get("source") or row.get("path")
        note = Path(source)
        if note.is_absolute():
            if not note.is_relative_to(repo):
                continue
            note = note.relative_to(repo)
        if row.get("kind") == "history" and not note.suffix:
            note = note.with_suffix(".md")
        evidence.append({"source": note.as_posix(), "text": row.get("entry", "")[:2500]})
    return evidence[:limit]


_SEARCH_INSTRUCTION = (
    '你是 amem 知识库检索助手。结合本机日期和前文理解问题，自行决定查哪些资料。'
    '每步返回 {"actions":[...]} 调用一个或多个只读检索工具，每步最多三个。'
    '工具参数示例：{"tool":"daily","date":"2026-01-01"} 读取某天日报的结构化章节；'
    '{"tool":"search","query":"具体词","scope":"all"} 搜索，scope 可选 all、memory、docs、daily、sessions、history、tasks；'
    '{"tool":"read_note","path":"projects/demo.md","start_line":1} 读库内 Markdown，最多 80 行，可继续读。'
    '遇到今天、昨天、上周等时间表达，按 local_date 计算日期并调用 daily；可以连续查多个日期。'
    '可根据结果改词、换范围、打开笔记。搜索词尽量短；给了 keywords_hint 时优先尝试该提示。'
    '回答时返回 {"answer":"结论","citations":[证据编号]}，只能引用 evidence 里的实际编号。'
    '限定 project 时只回答该项目。区分历史记录与实时状态；部署请求与成功分开。'
    '日报概览先给主要行动、按项目的提交/文件/行数以及交付物数量和主要地址；'
    '需要明细时列 SHA 和地址，必要时 read_note 看完整日报。区分创建、更新、引用和作者。'
    '给出有证据的部分，明确还缺什么，不可把仓库总计直接归为个人产出。'
    'retrieval_hints 是以前验证过的检索提示，可用来起步，结论仍须重查。'
    '如果本轮发现可复用的项目、功能或资料简称，可在回答中加 search_hints，例如 '
    '[{"alias":"问句中的功能简称","evidence_id":3}]。编号必须来自本轮有效的 search，且被本次回答引用。'
    '不要保存时间指代、完整问题、状态或秘密。'
)


def _retrieve(repo: Path, action: dict, project: str, limit: int) -> list[dict]:
    tool = action.get("tool")
    if tool == "daily":
        day = date.fromisoformat(action["date"]).isoformat()
        return _daily_evidence(repo, day, compact=True)
    if tool == "search":
        terms = action["query"].strip()[:180]
        return _search_evidence(repo, terms, project, min(limit, 3), action.get("scope", "all")) if terms else []
    if tool == "read_note":
        source = action["path"]
        path = _vault_note(repo, source)
        start = action.get("start_line", 1)
        if type(start) is not int or not 1 <= start <= 100_000:
            raise ValueError("start_line 无效")
        if path is None:
            return []
        lines = []
        chars = 0
        with path.open(encoding="utf-8", errors="replace") as note:
            for line in islice(note, start - 1, start + 79):
                if lines and chars + len(line) > 4500:
                    break
                lines.append(line[:4500])
                chars += len(line)
        body = "".join(lines).strip()
        return [{"source": source, "text": body, "start_line": start, "next_line": start + len(lines)}] if body else []
    raise ValueError("未知检索工具")


def _load_hints(repo: Path, query: str, project: str) -> list[dict]:
    if not (repo / ".amem" / "knowledge.sqlite3").is_file():
        return []
    with _index(repo) as db:
        rows = db.execute(
            "SELECT alias, query, scope, source FROM retrieval_hint "
            "WHERE project=? AND instr(?, alias)>0 ORDER BY length(alias) DESC, rowid DESC LIMIT 5",
            (project, query.casefold()),
        )
        return [dict(row) for row in rows]


def _save_hints(repo: Path, query: str, project: str, proposals: object,
                citations: list[int], evidence: list[dict], searches: list[dict]) -> None:
    if not isinstance(proposals, list):
        return
    rows = []
    for proposal in proposals[:3]:
        if not isinstance(proposal, dict):
            continue
        alias = proposal.get("alias")
        evidence_id = proposal.get("evidence_id")
        if not isinstance(alias, str) or type(evidence_id) is not int or evidence_id not in citations:
            continue
        alias = alias.strip().casefold()
        if (not 2 <= len(alias) <= 48 or alias not in query.casefold() or redact_text(alias) != alias
                or re.search(r"今天|昨天|前天|明天|本周|上周|这周|日报|\d{4}-\d{2}-\d{2}|[?？]", alias)):
            continue
        for search in searches:
            request = search["request"]
            if request.get("tool") != "search" or evidence_id not in search.get("ids", []):
                continue
            terms = request["query"].strip()[:180]
            source = next(item["source"] for item in evidence if item["id"] == evidence_id)
            if 0 < len(terms) <= 120 and terms.casefold() != query.strip().casefold() and redact_text(terms) == terms:
                rows.append((project, alias, terms, request.get("scope", "all"), source))
            break
    if rows:
        with _index(repo) as db:
            db.executemany(
                "INSERT INTO retrieval_hint(project,alias,query,scope,source) VALUES(?,?,?,?,?) "
                "ON CONFLICT(project,alias) DO UPDATE SET query=excluded.query,scope=excluded.scope,source=excluded.source",
                rows,
            )


def _model_answer(query: str, repo: Path, project: str, keywords: str, limit: int,
                  live: list[dict], context: list[dict[str, str]]) -> dict:
    evidence = [dict(item, id=i) for i, item in enumerate(live, 1) if item.get("ok")]
    next_id = len(live) + 1
    searches = []
    hints = _load_hints(repo, query, project)
    for step in range(5):
        instruction = _SEARCH_INSTRUCTION if step < 4 else _SEARCH_INSTRUCTION + " 此轮检索已结束，请用现有证据回答。"
        try:
            reply = complete_json(instruction, {
                "query": query, "local_date": datetime.now().astimezone().date().isoformat(),
                "project": project, "keywords_hint": keywords, "recent_turns": context,
                "searches": searches, "evidence": evidence, "retrieval_hints": hints,
            })
        except ModelError as exc:
            raise ModelError(f"模型检索第 {step + 1} 轮 · {exc}") from exc
        conclusion = reply.get("answer")
        citations = reply.get("citations")
        if isinstance(conclusion, str) and conclusion.strip():
            ids = {item["id"] for item in evidence}
            if (not isinstance(citations, list) or not citations
                    or any(type(i) is not int or i not in ids for i in citations)):
                raise ModelError("回答缺少可核对的证据编号")
            result = {"mode": "llm", "answer": redact_text(conclusion), "citations": list(dict.fromkeys(citations)),
                      "keywords": keywords, "evidence": evidence, "live": live, "errors": []}
            try:
                _save_hints(repo, query, project, reply.get("search_hints"), citations, evidence, searches)
            except (OSError, sqlite3.Error):
                result["errors"].append("本轮搜索提示未能保存")
            days = {item["source"][6:-3] for item in evidence
                    if re.fullmatch(r"daily/\d{4}-\d{2}-\d{2}\.md", item["source"])}
            if len(days) == 1:
                result["date"] = days.pop()
            return result
        actions = reply.get("actions")
        if step == 4 or not isinstance(actions, list) or not actions:
            raise ModelError("模型未返回可用的检索操作或结论")
        for action in actions[:3]:
            if not isinstance(action, dict):
                continue
            request = {key: action[key] for key in ("tool", "query", "scope", "date", "path", "start_line")
                       if key in action and type(action[key]) in {str, int}}
            if any(item["request"] == request for item in searches):
                continue
            try:
                rows = _retrieve(repo, request, project, limit)
            except (KeyError, OSError, TypeError, ValueError):
                searches.append({"request": request, "error": "参数无效或资料无法读取"})
                continue
            ids = []
            for item in rows:
                existing = next((row for row in evidence if all(row.get(k) == v for k, v in item.items())), None)
                if existing:
                    ids.append(existing["id"])
                    continue
                evidence.append(dict(item, id=next_id))
                ids.append(next_id)
                next_id += 1
            searches.append({"request": request, "ids": ids})
            # Keep live checks and the most recent local evidence. IDs identify evidence across turns.
            persisted = [item for item in evidence if item["id"] <= len(live)]
            local = [item for item in evidence if item["id"] > len(live)]
            evidence = persisted + local[-limit:]
    raise ModelError("模型检索超出轮次上限")


def answer(query: str, *, repo: Path, keywords: str = "", project: str = "",
           limit: int = 8, use_model: bool = True, live: list[dict] | None = None,
           context: list[dict[str, str]] | None = None, prefer_local_daily: bool = False) -> dict:
    live = live or []
    errors = []
    day = _daily_question_date(query) if not (keywords or project) else None
    try:
        if use_model and not (prefer_local_daily and day) and model_configured():
            return _model_answer(query, repo, project, keywords, limit, live, context or [])
    except ModelError as exc:
        errors.append(str(exc))
    terms = day.isoformat() if day else keywords or query
    if day:
        evidence = _daily_evidence(repo, terms)
    else:
        evidence = []
        if not keywords:
            for hint in _load_hints(repo, query, project)[:2]:
                evidence = _search_evidence(repo, hint["query"], project, limit, hint["scope"])
                if evidence:
                    terms = hint["query"]
                    break
        if not evidence:
            evidence = _search_evidence(repo, terms, project, limit)
    result = {"mode": "fallback", "keywords": terms, "live": live, "errors": errors}
    rows = evidence[:limit] + [item for item in live if item.get("ok")]
    result["evidence"] = [dict(item, id=i) for i, item in enumerate(rows, 1)]
    if day:
        result["date"] = terms
        result["answer"], result["citations"] = summarize_daily(terms, result["evidence"][:min(limit, len(evidence))])
    return result
