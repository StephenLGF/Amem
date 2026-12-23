"""Retrieval-loop answering, local fallbacks, and knowledge-gap handling."""

from __future__ import annotations

import re
import sqlite3
from datetime import date, timedelta
from itertools import islice
from pathlib import Path

from amem.llm import ModelError


def _daily_question_date(query: str) -> date | None:
    from amem import knowledge as _k

    # Keep the fast path narrow: date mention alone inside a technical query
    # must not replace ordinary project/keyword search.
    raw = query.strip()
    english = re.fullmatch(
        r"(today|yesterday)(?:['’]s)?(?:\s+(?:daily\s+)?report)?[？?。！!\s]*", raw, re.I,
    )
    chinese = re.fullmatch(
        r"(?:(?:请问|我是问)\s*)?(?:我\s*)?"
        r"(今天|今日|昨天|昨日|前天|[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日)\s*"
        r"(?:(?:我\s*)?(?:都\s*)?(?:做了|看了|学会了|完成了|交付了)(?:什么|哪些|些什么)(?:事|工作|东西)?"
        r"|(?:有)?(?:什么|哪些)(?:工作|进展|产出|交付物)|(?:的\s*)?(?:工作)?日报)?[？?。！!\s]*",
        raw,
    )
    if not (english or chinese):
        return None
    day = (english or chinese)[1].casefold()
    offsets = {"今天": 0, "今日": 0, "today": 0, "昨天": 1, "昨日": 1, "yesterday": 1, "前天": 2}
    if day in offsets:
        return _k.datetime.now().astimezone().date() - timedelta(days=offsets[day])
    try:
        chinese_day = re.fullmatch(r"([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日", day)
        if chinese_day:
            return date(*map(int, chinese_day.groups()))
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
    from amem import knowledge as _k

    source = f"daily/{day}.md"
    path = _k._vault_note(repo, source)
    if path is None:
        return []
    note = path.read_text(encoding="utf-8")
    primary = (
        "## 今日进展与里程碑", "## 交付物清单", "## 代码改动与提交统计", _k.DAILY_READING, _k.DAILY_LEARNING,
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


# Source value is a small reranking factor, never a recall predicate.  Keep raw
# history/tasks at 1.0 and give curated project/daily conclusions a modest boost.
SOURCE_WEIGHTS = {
    "projects/": 1.2,
    "daily/": 1.2,
    "history/": 1.0,
    "tasks/": 1.0,
}
_DEFAULT_SOURCE_WEIGHT = 1.0
# 工作材料层：tasks/ 与 evals/ 是过程产物，不得作为业务问题的榜首答案。
SOURCE_TIERS = {
    "tasks/": 1,
    "evals/": 1,
}
# 工作材料来源：其结论可以进预备库等复核，但不进正式事实表。
WORKING_MATERIAL_SOURCES = ("tasks/", "evals/")


def _is_working_material(source: object, repo: Path | str | None = None) -> bool:
    """判断来源是否属于工作材料（过程产物），这类来源不直接进正式事实表。"""
    from amem import knowledge as _k

    value = _k._source_prefix(source, repo)
    return any(value == prefix.rstrip("/") or value.startswith(prefix)
               for prefix in _k.WORKING_MATERIAL_SOURCES)


def _source_weight(source: object, repo: Path | str | None = None) -> float:
    from amem import knowledge as _k

    value = _k._source_prefix(source, repo)
    for prefix, weight in _k.SOURCE_WEIGHTS.items():
        if value == prefix.rstrip("/") or value.startswith(prefix):
            return weight
    return _k._DEFAULT_SOURCE_WEIGHT


def _source_prefix(source: object, repo: Path | str | None = None) -> str:
    """来源路径归一化为仓库内相对路径（用于前缀判定）。"""
    value = str(source or "").strip().replace("\\", "/")
    path = Path(value).expanduser()
    if path.is_absolute() and repo is not None:
        try:
            value = path.resolve().relative_to(Path(repo).resolve()).as_posix()
        except (OSError, ValueError):
            pass
    while value.startswith("./"):
        value = value[2:]
    return value.lstrip("/")


def _source_tier(source: object, repo: Path | str | None = None) -> int:
    """来源分层：工作材料（tasks/、evals/）不得压在业务知识之上。

    评测集（evals/retrieval_queries.json）对全部样本一致禁止 tasks/ 与 evals/
    作为业务问题的答案来源，但允许它们被召回。分层只改顺序、不改召回集合。
    """
    from amem import knowledge as _k

    value = _k._source_prefix(source, repo)
    for prefix, tier in _k.SOURCE_TIERS.items():
        if value == prefix.rstrip("/") or value.startswith(prefix):
            return tier
    return 0


def rank_with_source_weights(
    entries: list[dict], *, repo: Path | str | None = None,
) -> list[dict]:
    """Stable source-tiered, source-weighted ordering of one recall window.

    The backend order is the relevance input.  This function deliberately has no
    limit or filtering parameter: every input entry occurs exactly once in the
    output, so weighting cannot change the recalled set or hide a raw source.
    Working material (tasks/, evals/) is ranked below business knowledge even
    when it matches the query better, because the retrieval evaluation set
    forbids it as the top answer.
    """
    from amem import knowledge as _k

    weighted = []
    for index, entry in enumerate(entries):
        source = entry.get("note_path") or entry.get("source") or entry.get("path")
        weight = _k._source_weight(source, repo)
        tier = _k._source_tier(source, repo)
        weighted.append((tier, weight / (index + 2), index, entry))
    weighted.sort(key=lambda item: (item[0], -item[1], item[2]))
    return [entry for _, _, _, entry in weighted]


def search_memory_with_source_weights(**kwargs) -> dict:
    """Apply source weights after the unchanged read-only backend recall."""
    from amem import knowledge as _k

    response = _k.search_memory(**kwargs)
    entries = _k.rank_with_source_weights(
        response["entries"], repo=response.get("memory_repo") or kwargs.get("memory_repo"),
    )
    return {**response, "entries": entries, "count": len(entries)}


def _search_evidence(repo: Path, terms: str, project: str, limit: int, scope: str = "all",
                     tags=(), source_day: str = "") -> list[dict]:
    from amem import knowledge as _k

    raw = _k.search_memory(query=terms, workspace=project, scope=scope, limit=limit,
                        memory_repo=repo, evidence_only_docs=True, tags=tags,
                        source_day=source_day)["entries"]
    return _k._evidence_from_rows(repo, raw, limit)


def _evidence_from_rows(repo: Path, raw: list[dict], limit: int) -> list[dict]:
    from amem import knowledge as _k

    evidence = []
    for row in raw:
        source = row.get("note_path") or row.get("source") or row.get("path")
        note = Path(source)
        if note.is_absolute():
            if not note.is_relative_to(repo):
                continue
            note = note.relative_to(repo)
        if row.get("kind") == "history" and not note.suffix:
            note = note.with_suffix(".md")
        item = {"source": note.as_posix(), "text": row.get("entry", "")[:2500]}
        if row.get("knowledge_tier") == "formal" and row.get("quote"):
            item["quote"] = row["quote"]
        if row.get("retrieval") == "elasticsearch":
            item.update({key: row[key] for key in (
                "start", "end", "version", "source_day", "fingerprint", "knowledge_id", "retrieval",
            ) if key in row})
        evidence.append(item)
    # Preserve the exact pre-weighting top-limit recall set, then reorder it.
    return _k.rank_with_source_weights(evidence[:limit], repo=repo)


_SEARCH_INSTRUCTION = (
    '你是 amem 知识库检索助手。结合本机日期和前文理解问题，自行决定查哪些资料。'
    '每步返回 {"actions":[...]} 调用一个或多个只读检索工具，每步最多三个。'
    '工具参数示例：{"tool":"daily","date":"2026-01-01"} 读取某天日报的结构化章节；'
    '{"tool":"search","query":"具体词","scope":"all","date":"可选YYYY-MM-DD"} 搜索，scope 可选 all、memory、docs、daily、sessions、history、tasks；按日期查当天记录时可传 date；'
    '{"tool":"read_note","path":"projects/demo.md","start_line":1} 读库内 Markdown，最多 80 行，可继续读。'
    '遇到今天、昨天、上周等时间表达，按 local_date 计算日期并调用 daily；可以连续查多个日期。'
    '可根据结果改词、换范围、打开笔记。搜索词尽量短；给了 keywords_hint 时优先尝试该提示。'
    '回答时返回 {"answer":"结论","citations":[证据编号]}，只能引用 evidence 里的实际编号。'
    '限定 project 时只回答该项目。区分历史记录与实时状态；部署请求与成功分开。'
    '日报概览先给主要行动、按项目的提交/文件/行数以及交付物数量和主要地址；'
    '需要明细时列 SHA 和地址，必要时 read_note 看完整日报。区分创建、更新、引用和作者。'
    '给出有证据的部分，明确还缺什么，不可把仓库总计直接归为个人产出。'
    'retrieval_hints 是以前验证过的检索提示，可用来起步，结论仍须重查。'
)


def _retrieve(repo: Path, action: dict, project: str, limit: int, tags=()) -> list[dict]:
    from amem import knowledge as _k

    tool = action.get("tool")
    if tags and tool != "search":
        return []
    if tool == "daily":
        day = date.fromisoformat(action["date"]).isoformat()
        return _k._daily_evidence(repo, day, compact=True)
    if tool == "search":
        terms = action["query"].strip()[:180]
        scope = action.get("scope", "all")
        source_day = ""
        if action.get("date"):
            source_day = date.fromisoformat(action["date"]).isoformat()
            if scope not in {"all", "memory"}:
                scope = "all"
        if tags and scope not in {"all", "memory"}:
            return []
        return _k._search_evidence(
            repo, terms, project, min(limit, 8), scope, tags=tags, source_day=source_day,
        ) if terms else []
    if tool == "read_note":
        source = action["path"]
        path = _k._vault_note(repo, source)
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
    from amem import knowledge as _k

    if not (repo / ".amem" / "knowledge.sqlite3").is_file():
        return []
    with _k._read_index(repo) as db:
        rows = db.execute(
            "SELECT alias, query, scope, source FROM retrieval_hint "
            "WHERE project=? AND instr(?, alias)>0 ORDER BY length(alias) DESC, rowid DESC LIMIT 5",
            (project, query.casefold()),
        )
        return [dict(row) for row in rows]


def _save_hints(repo: Path, query: str, project: str, proposals: object,
                citations: list[int], evidence: list[dict], searches: list[dict]) -> None:
    from amem import knowledge as _k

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
        if (not 2 <= len(alias) <= 48 or alias not in query.casefold() or _k.redact_text(alias) != alias
                or re.search(r"今天|昨天|前天|明天|本周|上周|这周|日报|\d{4}-\d{2}-\d{2}|[?？]", alias)):
            continue
        for search in searches:
            request = search["request"]
            if request.get("tool") != "search" or evidence_id not in search.get("ids", []):
                continue
            terms = request["query"].strip()[:180]
            source = next(item["source"] for item in evidence if item["id"] == evidence_id)
            if 0 < len(terms) <= 120 and terms.casefold() != query.strip().casefold() and _k.redact_text(terms) == terms:
                rows.append((project, alias, terms, request.get("scope", "all"), source))
            break
    if rows:
        with _k._index(repo) as db:
            db.executemany(
                "INSERT INTO retrieval_hint(project,alias,query,scope,source) VALUES(?,?,?,?,?) "
                "ON CONFLICT(project,alias) DO UPDATE SET query=excluded.query,scope=excluded.scope,source=excluded.source",
                rows,
            )


_INSUFFICIENT_ANSWER = re.compile(
    r"(?:资料|证据|信息|原文)(?:不足|不够|缺失)|"
    r"(?:没有|缺乏)(?:足够|可引用|可核验)?的?(?:资料|证据|原文)|"
    r"无法(?:基于|根据|从)(?:现有|以上|这些)?(?:资料|证据|原文)|"
    r"\b(?:insufficient|lack of)\s+(?:evidence|information)|\bknowledge_gap\b",
    re.I,
)
_GAP_ONLY_FOLLOWUP = re.compile(
    r"^(?:请|需要|建议|缺少|缺失|尚无|暂无|无法|没有|缺乏).{0,60}(?:原文|资料|证据|信息|提供|补充|确认)?$",
    re.I,
)


def _is_pure_insufficiency(conclusion: str) -> bool:
    """Distinguish a pure refusal from a cited partial answer that notes missing sub-parts."""
    from amem import knowledge as _k

    if not _k._INSUFFICIENT_ANSWER.search(conclusion):
        return False
    sentences = [part.strip() for part in re.split(r"[。！？!?;\n]+", conclusion) if part.strip()]
    if not sentences:
        return True
    substantive = [
        part for part in sentences
        if not _k._INSUFFICIENT_ANSWER.search(part) and not _k._GAP_ONLY_FOLLOWUP.match(part)
    ]
    return not substantive


def _model_answer(query: str, repo: Path, project: str, keywords: str, limit: int,
                  live: list[dict], context: list[dict[str, str]], *,
                  allow_gap: bool = False, evidence_seed: list[dict] | None = None,
                  save_hints: bool = False, tags=()) -> dict:
    from amem import knowledge as _k

    evidence = [dict(item, id=i) for i, item in enumerate(live, 1) if item.get("ok")]
    next_id = len(live) + 1
    for item in evidence_seed or []:
        evidence.append(dict(item, id=next_id))
        next_id += 1
    persisted_ids = next_id - 1

    def knowledge_gap(reason: str) -> dict:
        return {
            "mode": "knowledge_gap", "answer": "", "citations": [], "keywords": keywords,
            "evidence": evidence, "live": live, "errors": [], "knowledge_gap": _k.redact_text(reason),
        }

    searches = []
    hints = _k._load_hints(repo, query, project)
    for step in range(5):
        instruction = _k._SEARCH_INSTRUCTION if step < 4 else _k._SEARCH_INSTRUCTION + " 此轮检索已结束，请用现有证据回答。"
        try:
            reply = _k.complete_json(instruction, {
                "query": query, "local_date": _k.datetime.now().astimezone().date().isoformat(),
                "project": project, "keywords_hint": keywords, "tags_hint": list(tags),
                "recent_turns": context, "searches": searches, "evidence": evidence,
                "retrieval_hints": hints,
            })
        except ModelError as exc:
            raise ModelError(f"模型检索第 {step + 1} 轮 · {exc}") from exc
        conclusion = reply.get("answer")
        citations = reply.get("citations")
        declared_gap = reply.get("knowledge_gap") or reply.get("insufficient")
        if isinstance(conclusion, str) and conclusion.strip():
            ids = {item["id"] for item in evidence}
            valid_citations = (isinstance(citations, list) and bool(citations)
                               and all(type(i) is int and i in ids for i in citations))
            insufficient = bool(declared_gap) or (
                bool(_k._INSUFFICIENT_ANSWER.search(conclusion))
                and (not valid_citations or _k._is_pure_insufficiency(conclusion))
            )
            if allow_gap and insufficient:
                detail = declared_gap if isinstance(declared_gap, str) and declared_gap.strip() else conclusion
                return knowledge_gap(f"模型明确声明资料不足：{detail.strip()[:500]}")
            if not valid_citations:
                if allow_gap:
                    return knowledge_gap("模型回答缺少可引用的证据编号，需要取得可核验原文")
                raise ModelError("回答缺少可核对的证据编号")
            result = {"mode": "llm", "answer": _k.redact_text(conclusion), "citations": list(dict.fromkeys(citations)),
                      "keywords": keywords, "evidence": evidence, "live": live, "errors": []}
            if save_hints:
                try:
                    _k._save_hints(repo, query, project, reply.get("search_hints"), citations, evidence, searches)
                except (OSError, sqlite3.Error):
                    result["errors"].append("本轮搜索提示未能保存")
            days = {item["source"][6:-3] for item in evidence
                    if re.fullmatch(r"daily/\d{4}-\d{2}-\d{2}\.md", item["source"])}
            if len(days) == 1:
                result["date"] = days.pop()
            return result
        actions = reply.get("actions")
        if allow_gap and declared_gap:
            detail = declared_gap if isinstance(declared_gap, str) else "模型声明现有资料不足"
            return knowledge_gap(f"模型明确声明资料不足：{str(detail)[:500]}")
        if step == 4 or not isinstance(actions, list) or not actions:
            if allow_gap and not evidence:
                return knowledge_gap("库内检索没有取得可引用证据")
            raise ModelError("模型未返回可用的检索操作或结论")
        for action in actions[:3]:
            if not isinstance(action, dict):
                continue
            request = {key: action[key] for key in ("tool", "query", "scope", "date", "path", "start_line")
                       if key in action and type(action[key]) in {str, int}}
            if any(item["request"] == request for item in searches):
                continue
            try:
                rows = _k._retrieve(repo, request, project, limit, tags=tags)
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
            # Keep initially supplied/live evidence and the most recent local evidence.
            persisted = [item for item in evidence if item["id"] <= persisted_ids]
            local = [item for item in evidence if item["id"] > persisted_ids]
            evidence = persisted + local[-limit:]
    raise ModelError("模型检索超出轮次上限")


def _prepared_answer(repo: Path, query: str, keywords: str, project: str, limit: int,
                     live: list[dict], errors: list[str], tags=()) -> dict | None:
    """Local-only advisory response, after both formal scopes miss.

    Prepared rows have no shared formal tag identity.  An explicit tag filter
    therefore stays on formal evidence instead of leaking unexamined material.
    """
    from amem import knowledge as _k

    if tags:
        return None
    from amem.prepared_lookup import LABEL, find_prepared

    terms = keywords or query
    if any(row.get("ok") for row in live):
        return None
    from amem.store import _blend_query, _evaluation_echo
    matches = [m for m in find_prepared(repo, terms, project, limit) if not _evaluation_echo(terms, m)]
    if matches and _blend_query(terms) and _k._search_evidence(repo, terms, project, limit, "daily"):
        return None
    if not matches:
        return None
    if any(_k._search_evidence(repo, terms, project, limit, scope) for scope in ("memory", "docs")):
        return None
    if not keywords:
        for hint in _k._load_hints(repo, query, project)[:2]:
            if _k._search_evidence(repo, hint["query"], project, limit, "memory"):
                return None
    evidence = [dict(row, id=i) for i, row in enumerate(matches, 1)]
    label = f"正式库未命中。以下是{LABEL}，不是已确认结论。"
    answer_text = "\n".join([label, *[f"- {row['text']}（证据 {row['id']}）" for row in evidence]])
    return {
        "mode": "prepared_fallback", "knowledge_tier": "prepared", "verified": False,
        "answer": answer_text, "citations": [row["id"] for row in evidence],
        "keywords": terms, "evidence": evidence, "live": live, "errors": list(errors),
        "acquisition": {"attempted": False, "sources": [], "saved": [], "errors": [], "gap": None},
    }


def _fallback_answer(query: str, repo: Path, keywords: str, project: str, limit: int,
                     live: list[dict], day: date | None, errors: list[str], tags=(), indexed_rows=None) -> dict:
    from amem import knowledge as _k

    terms = day.isoformat() if day else keywords or query
    if day:
        evidence = _k._daily_evidence(repo, terms)
    elif indexed_rows:
        evidence = _k._evidence_from_rows(repo, indexed_rows, limit)
    else:
        evidence = []
        if not keywords:
            for hint in _k._load_hints(repo, query, project)[:2]:
                evidence = _k._search_evidence(
                    repo, hint["query"], project, limit, hint["scope"], tags=tags,
                )
                if evidence:
                    terms = hint["query"]
                    break
        if not evidence:
            evidence = _k._search_evidence(repo, terms, project, limit, tags=tags)
    result = {"mode": "fallback", "keywords": terms, "live": live, "errors": errors}
    rows = evidence[:limit] + [item for item in live if item.get("ok")]
    result["evidence"] = [dict(item, id=i) for i, item in enumerate(rows, 1)]
    if day:
        result["date"] = terms
        result["answer"], result["citations"] = _k.summarize_daily(terms, result["evidence"][:min(limit, len(evidence))])
        return result
    # Local retrieval never produces a conclusion. Say so explicitly instead of
    # handing an evidence list back as if it were an answer.
    result["evidence_only"] = True
    result["citations"] = []
    if result["evidence"]:
        result["answer"] = (
            f"未生成结论：本地检索到 {len(result['evidence'])} 条相关证据。"
        )
        result["hint"] = "可补充项目名或更具体的关键词。"
    else:
        result["answer"] = "未找到与问题相关的可靠证据。"
        result["hint"] = "请换个说法或补充关键词。"
    return result


def answer(query: str, *, repo: Path, keywords: str = "", project: str = "",
           limit: int = 8, use_model: bool = True, live: list[dict] | None = None,
           context: list[dict[str, str]] | None = None, prefer_local_daily: bool = False,
           auto_acquire: bool = False, code_repo: str = "", document: str = "",
           user_supplied_source: bool = False, tags=()) -> dict:
    """Answer from deposited material, with an optional scoped read on a gap.

    auto_acquire and live are inert compatibility arguments. A configured
    model may synthesize from the existing Vault. A scoped code/document
    read is only a local advisory, never sent to it or persisted as a fact.
    Tags are applied to every retrieval made for ask/chat/MCP alike.
    """
    from amem import knowledge as _k
    from amem.index_service import normalize_tags

    tags = normalize_tags(tags)
    live = []
    errors = []
    acquisition = {"attempted": False, "sources": [], "saved": [], "errors": [], "gap": None}
    gap_reason = ""
    day = _k._daily_question_date(query) if not (keywords or project or tags) else None
    try:
        if use_model and not (prefer_local_daily and day) and _k.model_configured():
            initial = _k._model_answer(
                query, repo, project, keywords, limit, live, context or [], allow_gap=True,
                save_hints=False, tags=tags,
            )
            if initial.get("mode") != "knowledge_gap":
                cited = set(initial.get("citations", []))
                accepted = any(
                    row.get("id") in cited and (
                        row.get("ok") or row.get("quote") or
                        row.get("source", "").startswith(("projects/", "docs/", "daily/")) or
                        row.get("source") in {"MEMORY.md", "learnings.md"}
                    )
                    for row in initial.get("evidence", [])
                )
                if day is None and not accepted:
                    prepared = _k._prepared_answer(
                        repo, query, keywords, project, limit, live, errors, tags=tags,
                    )
                    if prepared is not None:
                        return prepared
                initial["acquisition"] = acquisition
                return initial
            gap_reason = initial.get("knowledge_gap") or "本地证据不足"
    except ModelError as exc:
        # A model transport failure is not itself evidence of a knowledge gap.
        errors.append(str(exc))

    indexed_rows = []
    from amem.store import _blend_query, _evaluation_echo, _answer_hits
    if day is None and not _blend_query(keywords or query):
        from amem.index_service import search_indexed
        indexed_rows = search_indexed(repo, keywords or query, project=_k.project_slug(project),
                                      tags=tags, limit=limit)
        indexed_rows = [h for h in _answer_hits(indexed_rows) if not _evaluation_echo(keywords or query, h)]
    if day is None and not indexed_rows:
        prepared = _k._prepared_answer(repo, query, keywords, project, limit, live, errors, tags=tags)
        if prepared is not None:
            return prepared

    result = _k._fallback_answer(query, repo, keywords, project, limit, live, day, errors,
                              tags=tags, indexed_rows=indexed_rows)
    result["acquisition"] = acquisition
    if day is None and not tags and (gap_reason or not result["evidence"]) and (code_repo or document):
        from amem.gap_evidence import code_evidence, document_evidence

        terms = keywords or query
        rows = (document_evidence(document, terms, user_supplied=user_supplied_source)
                if document else code_evidence(code_repo, terms, limit, user_supplied=user_supplied_source))
        if rows:
            supplied = [dict(item, id=i) for i, item in enumerate(rows[:limit], 1)]
            return {
                **result, "mode": "scoped_read_fallback", "knowledge_tier": "read_only_reference",
                "verified": False, "evidence": supplied, "citations": [item["id"] for item in supplied],
                "answer": "库内证据不足。以下是本次只读补证，不是已确认知识，未自动入库。",
                "hint": "如需沉淀，由 Agent 显式提交原文或带证据的候选，再提炼和验收。",
            }
    if gap_reason:
        result["knowledge_gap"] = gap_reason
        result["hint"] = "请负责该来源的 Agent 通过 amem ingest 或 amem submit 提交原文或证据，再查询。"
        if gap_reason not in result["errors"]:
            result["errors"].append(gap_reason)
    return result
