"""CLI entry point for standalone cross-agent Obsidian shared memory (amem)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from amem import __version__
from amem.history import ALL_SOURCES, sync_history
from amem.store import (
    daily_note_path,
    handle_agent_hook,
    log_daily_progress,
    promote_note,
    remember_fact,
    search_memory,
)
from amem.usage_metrics import ENTRY_CLI_ASK, ENTRY_CLI_SEARCH

# USAGE 由文件末尾的命令表渲染生成（见 _render_usage），帮助与分发保持同源。


SUBCOMMAND_HELP: dict[str, str] = {
    "submit": """amem submit - 提交结构化记录，日报/资产事实直接记录；推算和长期知识先入预备库。原始文件用 amem ingest。

用法：
  amem submit --file PATH|- [--json] [--memory-repo DIR]
  amem submit --help

说明：
  - JSON 对象必填 kind/agent/project/key/title/summary/evidence，其中 kind 为 daily|doc|learn|remember。
  - daily 对话可传 priority=high，需附 session 证据，普通提交默认 normal。
  - evidence 至少一条 {\"type\":\"commit|doc|pr|session|task|file\",\"ref\":\"...\"}。
  - daily 另必填 status(done|doing|blocked)；doc 必填 location/role，prd|ref 必须有结构化 body；
    learn 必填 before；remember 必填 section。
  - 未知字段、非法类型、缺失字段和错误枚举都会逐字段报错并给出示例；校验失败绝不落盘。
  - 同一稳定 key 的合法提交原地更新；MCP 对应工具为 memory_submit，接收同一个 JSON 对象。
  - 兼容：amem daily log / docs add / remember / learn 保留，历史自动化可继续调用。

日报示例（daily.json）：
  {"kind":"daily","agent":"codex","project":"amem","key":"submit-contract",
   "title":"统一 Agent 提交入口","summary":"新增 schema 校验并复用现有存储","status":"done",
   "evidence":[{"type":"commit","ref":"1234567890abcdef1234567890abcdef12345678"}]}

文档 PRD 示例：
  {"kind":"doc","agent":"codex","project":"amem","key":"prd-submit-contract",
   "title":"统一提交协议 PRD","summary":"PRD 要点已归档",
   "location":"https://example.feishu.cn/docx/<token>","role":"prd",
   "body":"## 核心诉求\\n- Agent 统一走 amem submit\\n- 校验失败不落盘",
   "evidence":[{"type":"doc","ref":"https://example.feishu.cn/docx/<token>"}]}

stdin 提交：
  cat daily.json | amem submit --file - --json
""",
    "daily": """amem daily - 每日工作进度与日报查看

用法：
  amem daily log --title 标题 [--summary 摘要] [--project 项目] [--workspace 目录]
                 [--status done|doing|todo|blocked] [--agent 来源] [--key 稳定key]
                 [--date YYYY-MM-DD] [--memory-repo DIR] [--json]
  amem daily show [--date YYYY-MM-DD] [--memory-repo DIR] [--json]

示例：
  amem daily log --project apps --key apps-sec --status doing --title "二轮漏洞整改" --summary "本地修 6 项，剩余 P0 待复测"
  amem daily show --date 2026-12-11

Agent 日常写入请优先使用：amem submit --file - （带 evidence，共享校验；本命令保留兼容）
""",
    "docs": """amem docs - 跨项目横向文档、飞书表格、PR 与外部 PRD 索引（docs/INDEX.md + docs/refs/）

用法：
  amem docs add --title 标题 --location URL或本地路径
                [--kind auto|feishu-doc|feishu-base|feishu-sheet|feishu-wiki|local-doc|pr]
                [--role output|prd|ref] [--summary 一句话简介] [--body 结构化要点 | --body-file FILE]
                [--aliases "别名1,别名2"] [--project 项目] [--key 稳定key] [--commit] [--json]
  amem docs search [关键词] [--kind all|feishu|local-doc|pr|...] [--role all|output|input|prd|ref] [--project 项目] [--json]
  amem docs list [--kind all|feishu|local-doc|pr|...] [--role all|output|input|prd|ref] [--json]
  amem docs sync [--memory-repo DIR] [--json]

示例：
  amem docs search "二轮漏洞扫描清单"
  amem docs add --role prd --title "目录删除需求" --location "https://..." --project plugin-test-manager --key prd-folder --body "## 核心诉求..."

Agent 日常写入请优先使用：amem submit --file - （kind=doc，带 evidence；本命令保留兼容）
""",
    "remember": """amem remember - 写入/原地更新项目功能知识库（projects/<repo>.md）

用法：
  amem remember --title 标题 --summary 结论 [--topic projects/NAME|learnings] [--section 功能模块]
                [--before 原认知] [--workspace 目录] [--source 来源] [--body-file 长笔记] [--commit] [--json]

示例：
  amem remember --topic projects/plugin-test-manager --section "测试用例库与目录树管理" --title "空目录删除规则" --summary "仅目录内存在事项时展示勾选项与进度条"

Agent 日常写入请优先使用：amem submit --file - （kind=remember，带 evidence；本命令保留兼容）
""",
    "learn": """amem learn - 记录个人认知纠偏与经验（learnings.md）

用法：
  amem learn --title 主题 --summary 纠正后的结论 [--before 原认知] [--section 领域分类]
             [--project 关联项目] [--source 讨论或PR来源] [--commit] [--json]

示例：
  amem learn --title "项目知识库按功能写" --before "堆历史会话和日报链接" --summary "按功能模块写常青文档，演进交给 Git" --source "Obsidian 讨论"

Agent 日常写入请优先使用：amem submit --file - （kind=learn，带 evidence；本命令保留兼容）
""",
    "promote": """amem promote - 将 TB 任务或历史会话笔记提炼进长期记忆

用法：
  amem promote NOTE_REF [--summary 提炼摘要] [--topic projects/NAME] [--scope 范围] [--commit] [--json]
""",
    "search": """amem search - 按关键词直接检索，不调用模型

用法：
  amem search [关键词] [--scope all|docs|memory|daily|sessions|history|tasks] [--workspace 项目]
              [--date YYYY-MM-DD] [--tag 标签 ...] [--limit N] [--no-history] [--json]
  amem search history [--project 项目] [--limit N] [--json]
  amem search -- history  # 检索字面关键词 history，不列历史

  --tag 可重复或用逗号分隔，多个标签取 AND；标签模式仅查本地复核后的正式知识。
""",
    "git-report": """amem git-report - 精确统计某日 Git 提交（SHA/主题/文件/增删行数）与未提交改动

用法：
  amem git-report [--date YYYY-MM-DD] [--repo 仓库路径 ...] [--include-uncommitted] [--json]
""",
    "history": """amem history - 清洗归档本机各 AI 会话、Git 统计与 TB 任务/流水线产物

用法：
  amem history sync [--sources antigravity,codex,claude,cursor,dsh,openclaw,tb] [--since YYYY-MM-DD] [--memory-repo DIR] [--json]
""",
    "ingest": """amem ingest - 导入本地文档（脱敏落 sessions/inputs/）并加入 distill 待提炼队列

用法：
  amem ingest FILE_PATH [--project 项目] [--memory-repo DIR] [--json]
""",
    "distill": """amem distill - 提炼有原文依据的可检索知识

用法：
  amem distill list [--pending] [--project 项目] [--date YYYY-MM-DD] [--limit 20] [--offset 0] [--json]
  amem distill requeue [--since YYYY-MM-DD] [--project 项目] [--path 相对路径] [--outdated-only] [--memory-repo DIR] [--json]
  amem distill SOURCE_ID [--memory-repo DIR] [--json]
  amem distill [--limit N] [--project 项目] [--memory-repo DIR] [--json]
  amem distill --status [--limit N] [--project 项目] [--json]  # 含失败队列与 failed
""",
    "index": """amem index - 显式回填、同步并查看本地证据检索索引

用法：
  amem index rebuild [--memory-repo DIR] [--json]
  amem index sync [--memory-repo DIR] [--json]
  amem index status [--memory-repo DIR] [--json]

设置 AMEM_ES_URL 启用同机 Elasticsearch，显式留空可停用。
仅默认记忆库在未设置 AMEM_ES_URL 时读取私有本机 ES 配置；其它记忆库默认关闭。
检索返回经 SQLite 片段哈希、来源状态、项目和标签核对的索引引文。
""",
    "exam": """amem exam - 可演变知识的证据排异与认证

用法：
  amem exam list [--project 项目] [--limit N] [--memory-repo DIR] [--json]
  amem exam run ID [--project 项目] [--memory-repo DIR] [--json]
  amem exam show ID [--memory-repo DIR] [--json]
  amem exam recheck ID [--project 项目] [--memory-repo DIR] [--json]
  amem exam batch [--project 项目] [--limit 1-30] [--memory-repo DIR] [--json]

说明：
  - 无法用可信转变解释的多来源分歧才需要认证；直接核对当前证据，不调用模型。
  - 认证只影响相关结果的排序，不晋级、不搬库，也不改写历史回执。
  - promote、--auto-promote、--due-only 和按期复考只保留为旧版迁移工具，
    必须显式设置 AMEM_LEGACY_EXAM=1，不应部署到普通 Agent 或定时任务。
""",
    "ask": """amem ask - 默认由模型理解提问并给出带引用的回答；--no-llm 只看本地证据。

用法：
  amem ask "问题" [--keywords 关键词] [--project 项目] [--tag 标签 ...] [--llm | --no-llm]
           [--repo 代码仓 | --doc 文档] [--no-history] [--json]

说明：
  - 未给开关时：已配置模型则让模型自主检索并作答，未配置模型则退回本地检索
  - --llm：强制模型理解提问；--no-llm：只做本地检索与摘要，不调用模型
  - 优先查已提交的资料。缺证且明确指定 --repo 或 --doc 时，只读补证，不自动入库
  - --repo 绝对本地 Git 根目录：只读受控代码；--doc 需求或设计文档：只读一篇飞书/Lark 文档
  - 旧 commit/branch/pr/pr-repo/card/profile 参数仅兼容解析，不查 PR、卡片或远端历史
  - 一般问题的本地检索模式只列证据；日报仍可本地摘要
  - --no-history 不记录本次查询及用量计数；AMEM_NO_SEARCH_HISTORY=1 全局停用
""",
    "chat": """amem chat - 多轮只读问答，可在缺证时读指定代码或需求/设计文档，不自动入库

用法：
  amem chat [--project 项目] [--limit N] [--memory-repo DIR] [--repo 代码仓 | --doc 文档]
            [--no-llm] [--no-history] [--json]

默认使用已配置模型回答，包括日报。--no-llm 仅做本地检索和摘要；--no-history 不记录用量计数。
""",
    "status": """amem status - 只读查看归档同步、知识整理与近七天检索用量状态

用法：
  amem status [--memory-repo DIR] [--json]

说明：
  - 读取本机归档/整理状态，并以只读 SQLite 实时计算待提炼数量
  - 近七天跨入口聚合只含调用次数、命中数和入口，不含查询、原文或路径
  - 状态或索引不可用时对应字段为 null；不初始化数据库、不联网、不调用模型
""",
    "mcp": """amem mcp - 启动独立 stdio MCP Server（挂载到 Antigravity / Codex / Claude / DSH）

用法：
  amem mcp [--memory-repo DIR]
""",
    "hook": """amem hook - Agent 会话结束自动记录钩子

用法：
  amem hook antigravity-stop|claude-stop|codex-notify [--memory-repo DIR] [PAYLOAD]
""",
}


def main(argv: list[str] | None = None) -> int:
    """命令分发：查 _COMMAND_INDEX，帮助文本与实现共用同一张表。"""
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in {"-h", "--help", "help"}:
        if len(argv) >= 2 and argv[0] == "help":
            target = argv[1].strip().lower()
            detail = _command_help(target)
            if detail:
                print(detail, end="")
                return 0
            print(f"amem: 未知子命令 '{argv[1]}'\n", file=sys.stderr)
            print(USAGE, end="", file=sys.stderr)
            return 2
        print(USAGE, end="")
        return 0
    if argv[0] in {"-V", "--version", "version"}:
        print(f"amem {__version__}")
        return 0
    cmd, rest = argv[0], argv[1:]
    command = _COMMAND_INDEX.get(cmd)
    if command is None:
        print(f"unknown command: {cmd}\n", file=sys.stderr)
        print(USAGE, end="", file=sys.stderr)
        return 2
    try:
        from amem.source_integrity import assert_clean_code

        assert_clean_code()
        return command.handler(rest)
    except (ValueError, FileNotFoundError, OSError, RuntimeError) as exc:
        print(f"amem: {exc}", file=sys.stderr)
        return 1


def _status_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _maintenance_summary() -> dict:
    """Read the real scheduled-maintenance summary without exposing parse errors."""
    path = Path.home() / "Library" / "Application Support" / "amem" / "knowledge-maintenance.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _live_extraction_counts(repo: Path) -> tuple[int | None, int | None, int | None]:
    """只读实时队列：daily=ingest 新资料，historical=其余归档，awaiting_exam=待考试。

    定时维护摘要由 run_scheduled 写入，没有 daily_since；队列按路径而非日期划分，
    与 maintenance.run_ingest_only / backlog 的口径一致。绝不创建或迁移索引。
    """
    import sqlite3
    from contextlib import closing

    from amem.knowledge import _INGEST_PATH_SQL

    database = repo / ".amem" / "knowledge.sqlite3"
    if not database.is_file():
        return None, None, None
    try:
        # A URI is required so mode=ro cannot create a missing database.
        uri = database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            cols = {r[1] for r in connection.execute("PRAGMA table_info(source)")}
            queued = "(state='pending' OR redistill_requested=1)" if "redistill_requested" in cols else "state='pending'"
            row = connection.execute(
                f"""
                SELECT count(CASE WHEN {queued} AND {_INGEST_PATH_SQL} THEN 1 END),
                       count(CASE WHEN {queued} AND NOT {_INGEST_PATH_SQL} THEN 1 END),
                       count(CASE WHEN state='awaiting_exam' THEN 1 END)
                FROM source
                """
            ).fetchone()
        return (int(row[0]), int(row[1]), int(row[2])) if row is not None else (None, None, None)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        # Old, partial, corrupt, or unreadable indexes have no live counts.
        return None, None, None


def _cmd_status(argv: list[str]) -> int:
    from amem.health import read_status
    from amem.store import resolve_memory_repo

    parser = argparse.ArgumentParser(
        prog="amem status",
        description="只读查看归档同步与知识整理状态；不初始化数据库、不联网、不调用模型。",
    )
    parser.add_argument("--memory-repo", help="记忆仓库目录（默认与全局配置一致）")
    parser.add_argument("--json", action="store_true", help="输出白名单字段的 JSON")
    parser.add_argument("--pipeline", action="store_true", help="查看各阶段按日和 Agent 汇总的日志")
    parser.add_argument("--since", default="", help="日志起始日 YYYY-MM-DD")
    parser.add_argument("--expected-agents", default="", help="在有观测的日期对照预期 Agent，逗号分隔")
    args = parser.parse_args(argv)
    if args.pipeline:
        from amem.pipeline_log import pipeline_report
        from amem.store import resolve_memory_repo
        try:
            report = pipeline_report(resolve_memory_repo(args.memory_repo), since=args.since,
                                     expected_agents=args.expected_agents.split(","))
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(report, ensure_ascii=False, indent=None if args.json else 2))
        return 0
    if args.since or args.expected_agents:
        parser.error("--since / --expected-agents 需要 --pipeline")
    repo = resolve_memory_repo(args.memory_repo)
    from amem.query_history import usage
    from amem.usage_metrics import usage as search_usage
    from amem.health import distill_window
    result = read_status(repo)
    window = distill_window(repo)
    if window:
        result["distill_7d"] = window
    result["cli_usage_7d"] = usage(repo)
    cross_entry_usage = search_usage(repo)
    # Preserve the legacy empty-status JSON shape until a metrics table exists.
    if cross_entry_usage is not None:
        result["search_usage_7d"] = cross_entry_usage
    base = result["extraction"]
    maintenance = _maintenance_summary()
    daily, historical, awaiting_exam = _live_extraction_counts(repo)
    result["extraction"] = {
        "distill_backend": base["distill_backend"],
        "scope": _status_text(maintenance.get("scope")),
        "completed_at": _status_text(maintenance.get("completed_at")),
        # 实时队列优先；索引不可用时保留 read_status 的兼容值（通常为 null）。
        "daily_pending": daily if daily is not None else base["daily_pending"],
        "historical_pending": historical if historical is not None else base["historical_pending"],
        "awaiting_exam": awaiting_exam,
        "error_count": base["error_count"],
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
        return 0
    def display(value: object) -> str:
        return "null" if value is None else str(value)

    archive, extraction = result["archive"], result["extraction"]
    counts = result["cli_usage_7d"]
    if counts is not None:
        print(f"近七天本机 CLI 留存查询 {counts['queries']} 次，其中 {counts['with_hits']} 次有检索结果")
    search_counts = result.get("search_usage_7d")
    if isinstance(search_counts, dict):
        print(f"近七天跨入口检索 {search_counts['total_calls']} 次，"
              f"共命中 {search_counts['total_hits']} 条")
        entry_summary = "、".join(
            f"{name} {row['calls']} 次/{row['hits']} 条"
            for name, row in search_counts["by_entrypoint"].items() if row["calls"]
        )
        if entry_summary:
            print(f"  入口：{entry_summary}")
    print("归档同步：")
    print(f"  最后成功：{display(archive['last_success'])}")
    print(f"  清洗后端：{display(archive['cleanup_backend'])}")
    print("知识整理：")
    if window:
        for key, label in (("attempts", "尝试"), ("latest_by_source", "来源最近结果")):
            stats = window[key]
            print(f"  七天{label} {sum(stats.values())}，产生候选 {stats.get('staged', 0)}，"
                  f"无事实 {stats.get('no_fact', 0)}，失败 {stats.get('error', 0)}")
    print(f"  提炼后端：{display(extraction['distill_backend'])}")
    print(f"  维护范围：{display(extraction['scope'])}")
    print(f"  最近完成：{display(extraction['completed_at'])}")
    print(f"  每日待提炼：{display(extraction['daily_pending'])}（ingest 新资料）")
    print(f"  历史待提炼：{display(extraction['historical_pending'])}（归档 history/tasks）")
    print(f"  已提炼来源（awaiting_exam，旧状态）：{display(extraction['awaiting_exam'])}")
    print(f"  上次失败数：{display(extraction['error_count'])}")
    return 0


def _cmd_submit(argv: list[str]) -> int:
    from amem.submission import SubmissionError, example_for, submit_memory

    p = argparse.ArgumentParser(
        prog="amem submit",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Agent 结构化记录入口：读取 JSON 并校验格式及证据引用，"
            "日报/资产事实可直写；learn/remember 或 claim_kind=inferred 只入预备库。原始文件用 amem ingest。"
        ),
        epilog=(
            "必填：kind(daily|doc|learn|remember), agent, project, key, title, summary, evidence。\n"
            "  daily 另需 status(done|doing|blocked)；doc 需 location/role（role=prd|ref 时需 body）；\n"
            "  learn 需 before；remember 需 section。evidence 每项为 {type,ref}，\n"
            "  type 仅限 commit/doc/pr/session/task/file。\n\n"
            "示例：\n"
            '  amem submit --file daily.json --json\n'
            '  cat payload.json | amem submit --file - --memory-repo ~/agent-memory --json\n'
            '  amem submit --file payload.json --json\n\n'
            "日报 JSON 示例：\n"
            + json.dumps(example_for("daily"), ensure_ascii=False, indent=2)
            + "\n\n文档 PRD JSON 示例：\n"
            + json.dumps(example_for("doc"), ensure_ascii=False, indent=2)
        ),
    )
    p.add_argument("--file", required=True, metavar="PATH|-", help="JSON 文件路径；- 表示从 stdin 读取")
    p.add_argument("--json", action="store_true", help="以 JSON 输出结果或结构化错误")
    p.add_argument("--memory-repo", help="记忆仓库目录（默认 AMEM_REPO 或 ~/agent-memory）")
    a = p.parse_args(argv)

    try:
        raw = sys.stdin.read() if a.file == "-" else Path(a.file).expanduser().read_text(encoding="utf-8")
    except OSError as exc:
        if a.json:
            print(json.dumps({
                "ok": False,
                "error": f"无法读取 --file：{exc}",
                "example": example_for("daily"),
            }, ensure_ascii=False))
        else:
            print(f"amem: 无法读取 --file：{exc}", file=sys.stderr)
        return 1
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        message = f"字段 file 不是合法 JSON：{exc.msg}（第 {exc.lineno} 行第 {exc.colno} 列）"
        if a.json:
            print(json.dumps({
                "ok": False,
                "error": message,
                "errors": [message],
                "example": example_for("daily"),
            }, ensure_ascii=False))
        else:
            print(f"amem: {message}；示例：{json.dumps(example_for('daily'), ensure_ascii=False)}", file=sys.stderr)
        return 1
    try:
        result = submit_memory(payload, memory_repo=a.memory_repo)
    except SubmissionError as exc:
        if a.json:
            print(json.dumps({"ok": False, **exc.payload()}, ensure_ascii=False))
        else:
            print(f"amem: {exc}", file=sys.stderr)
        return 1

    if a.json:
        print(json.dumps({"ok": True, **result}, ensure_ascii=False))
        return 0
    kind = result.get("submission_kind", "memory")
    if result.get("stage") == "prepared":
        print(f"待考试 · {result['candidate_id']}（未入正式库）")
        return 0
    target = (
        result.get("path")
        or result.get("topic_path")
        or result.get("index_path")
        or result.get("note_path")
        or result.get("memory_repo")
    )
    verb = "updated" if result.get("updated_existing") else "submitted"
    print(f"{verb} {kind} [{result.get('submitted_key')}] -> {target}")
    print(f"  evidence: {len(result.get('evidence') or [])} 条；校验通过，已复用现有存储")
    return 0


def _ask_uses_model(force_model: bool, force_local: bool) -> bool:
    """Decide whether an ask call goes through the model.

    Default: use the model when one is configured. ``--no-llm`` forces local
    retrieval, ``--llm`` forces the model even if configuration looks absent
    (the call itself then surfaces the real error).
    """
    if force_model:
        return True
    if force_local:
        return False
    from amem.knowledge import model_configured

    return model_configured()


def _cmd_distill_list(argv: list[str]) -> int:
    from datetime import date
    from amem.knowledge import pending_source_page
    from amem.store import resolve_memory_repo

    parser = argparse.ArgumentParser(prog="amem distill list", description="只读列出已登记原文、队列状态及已记账的完成次数")
    parser.add_argument("--project", default="", help="精确项目名")
    parser.add_argument("--pending", action="store_true", help="仅列当前待提炼来源")
    parser.add_argument("--date", default="", help="登记日期 YYYY-MM-DD")
    parser.add_argument("--limit", type=int, default=20, help="每页 1–100 项，默认 20")
    parser.add_argument("--offset", type=int, default=0, help="跳过前 N 项，默认 0")
    parser.add_argument("--memory-repo")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.date and date.fromisoformat(args.date).isoformat() != args.date:
            raise ValueError("--date 需要 YYYY-MM-DD")
        result = pending_source_page(resolve_memory_repo(args.memory_repo), project=args.project,
                                     source_day=args.date, limit=args.limit, offset=args.offset, pending_only=args.pending)
    except ValueError as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        for row in result["sources"]:
            print(f"{row['source_day'] or '-'}  {row['project'] or '-'}  {row['source_id'] or '-'}  {row['path']}  {row['state']}  提炼完成={row['distill_count']}  失败尝试={row['attempts']}")
        print(f"原文 {result['source_total']} 份，待提炼 {result['pending']} 份；本页 {result['count']} 项（offset={result['offset']}）。次数仅统计已记账的完成回执。")
    return 0


def _cmd_distill_requeue(argv: list[str]) -> int:
    from amem.knowledge import requeue_sources
    from amem.store import resolve_memory_repo

    parser = argparse.ArgumentParser(prog="amem distill requeue")
    parser.add_argument("--memory-repo")
    parser.add_argument("--since", default="", help="仅重排该日期及之后的来源（YYYY-MM-DD）")
    parser.add_argument("--project", default="", help="仅重排指定项目")
    parser.add_argument("--path", default="", help="仅重排指定相对路径")
    parser.add_argument("--outdated-only", action="store_true",
                        help="仅重排提炼版本落后于当前策略版本的来源")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = requeue_sources(
            resolve_memory_repo(args.memory_repo),
            since=args.since,
            project=args.project,
            source_path=args.path,
            outdated_only=args.outdated_only,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"已重新入队 {result['requeued']} 份来源（目标提炼版本：{result['extractor_version']}）；存量检索数据保持可用，提炼完成后原子替换。")
    return 0


def _cmd_knowledge(command: str, argv: list[str]) -> int:
    if command == "distill" and argv[:1] == ["list"]:
        return _cmd_distill_list(argv[1:])
    if command == "distill" and argv[:1] == ["requeue"]:
        return _cmd_distill_requeue(argv[1:])
    from amem.knowledge import answer, distill, ingest_file, queue_status
    from amem.store import resolve_memory_repo

    parser = argparse.ArgumentParser(prog=f"amem {command}")
    parser.add_argument("--memory-repo")
    parser.add_argument("--project", default="")
    parser.add_argument("--json", action="store_true")
    if command == "ingest":
        parser.add_argument("path", type=Path)
        parser.add_argument("--agent", default=os.environ.get("AMEM_AGENT", ""), help="来源 Agent，用于接收日志")
        parser.add_argument("--source-day", default="", help="原始事件的北京时间日期 YYYY-MM-DD，不填则按接收日期")
    else:
        parser.add_argument("--limit", type=int, default=3 if command == "distill" else 8)
    if command == "distill":
        parser.add_argument("--status", action="store_true",
                            help="查看正常队列、两张失败队列和已丢弃数量")
        parser.add_argument("source_id", nargs="?")
    if command == "ask":
        parser.add_argument("query")
        parser.add_argument("--tag", "--tags", dest="tags", action="append", default=[],
                            help="正式知识标签；可重复或逗号分隔，多标签取 AND")
        model = parser.add_mutually_exclusive_group()
        model.add_argument("--llm", action="store_true", help="强制让模型理解提问并作答")
        model.add_argument("--no-llm", action="store_true", help="只做本地检索与摘要，不调用模型")
        parser.add_argument("--keywords", default="")
        parser.add_argument("--no-history", action="store_true", help="不记录本次查询")
        source = parser.add_mutually_exclusive_group()
        source.add_argument("--repo", default="", help="库内缺证时只读本地 Git 根目录中的代码")
        source.add_argument("--doc", default="", help="库内缺证时只读指定的一篇需求或设计文档")
        for option in ("commit", "branch", "pr", "pr-repo", "card", "profile"):
            parser.add_argument("--" + option, default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    repo = resolve_memory_repo(args.memory_repo)
    if command != "ingest" and not 1 <= args.limit <= 30:
        parser.error("--limit 取值 1–30")
    if command == "ingest":
        try:
            result = ingest_file(args.path, args.project, repo, agent=args.agent, source_day=args.source_day)
        except ValueError as exc:
            parser.error(str(exc))
    elif command == "distill":
        if args.source_id:
            if args.status:
                parser.error("source_id 不能与 --status 同用")
            import sqlite3
            from amem.knowledge import _read_index
            from amem.source_id import exact_path
            try:
                with _read_index(repo) as db:
                    source_path, fingerprint = exact_path(repo, db.execute("SELECT path, state, project, fingerprint FROM source"),
                                             args.source_id, args.project)
            except sqlite3.Error:
                parser.error("无法读取待提炼索引")
            except ValueError as exc:
                parser.error(str(exc))
            result = distill(repo, 1, args.project, source_path=source_path, expected_fingerprint=fingerprint)
        else:
            result = queue_status(repo, args.project, args.limit) if args.status else distill(repo, args.limit, args.project)
    else:
        result = answer(args.query, repo=repo, keywords=args.keywords, project=args.project,
                        limit=args.limit, use_model=_ask_uses_model(args.llm, args.no_llm),
                        prefer_local_daily=not args.llm, auto_acquire=False,
                        code_repo=args.repo, document=args.doc, user_supplied_source=True,
                        tags=args.tags)
        from amem.query_history import record

        evidence = result.get("evidence")
        hits = len(evidence) if isinstance(evidence, list) else 0
        record(repo, command="ask", query=args.query, project=args.project,
               hits=hits, disabled=args.no_history)
        from amem.usage_metrics import record as record_usage
        record_usage(repo, entrypoint=ENTRY_CLI_ASK, hits=hits, disabled=args.no_history)
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    return 0


def _cmd_index(argv: list[str]) -> int:
    from amem import index_service
    from amem.store import resolve_memory_repo

    parser = argparse.ArgumentParser(prog="amem index", description="正式知识索引维护")
    parser.add_argument("action", choices=("rebuild", "sync", "status"))
    parser.add_argument("--memory-repo")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    repo = resolve_memory_repo(args.memory_repo)
    operation = {
        "rebuild": index_service.rebuild,
        "sync": index_service.sync,
        "status": index_service.status,
    }[args.action]
    result = operation(repo)
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    return 0


def _cmd_daily(argv: list[str]) -> int:
    if not argv or argv[0] in {"-h", "--help"}:
        print("usage: amem daily log|show ...", file=sys.stderr)
        return 2 if not argv else 0
    action, rest = argv[0], argv[1:]
    if action == "log":
        p = argparse.ArgumentParser(prog="amem daily log")
        p.add_argument("--title", required=True)
        p.add_argument("--summary")
        p.add_argument("--project")
        p.add_argument("--workspace")
        p.add_argument("--status", default="done", choices=("done", "doing", "in_progress", "todo", "blocked"))
        p.add_argument("--agent", default="antigravity")
        p.add_argument("--source")
        p.add_argument("--source-id", help="绑定 ingest 回执的 source_id，须同时提供 --fingerprint")
        p.add_argument("--fingerprint", help="绑定 ingest 回执的材料版本")
        p.add_argument("--key")
        p.add_argument("--date")
        p.add_argument("--memory-repo")
        p.add_argument("--json", action="store_true")
        a = p.parse_args(rest)
        if a.source_id or a.fingerprint:
            from amem.knowledge import resolve_daily_ingest
            from amem.store import project_slug, resolve_memory_repo
            if a.source or not (a.source_id and a.fingerprint and a.key):
                p.error("关联 ingest 时须提供 --source-id、--fingerprint 和稳定的 --key，不再使用 --source")
            try:
                origin = resolve_daily_ingest(resolve_memory_repo(a.memory_repo), a.source_id, a.fingerprint)
            except ValueError as exc:
                p.error(str(exc))
            if a.date and a.date != origin["source_day"]:
                p.error("日报日期与已接收材料的原始日期不一致")
            if (a.project or a.workspace) and project_slug(a.project or a.workspace) != origin["project"]:
                p.error("日报项目与已接收材料的项目不一致")
            a.date = origin["source_day"]
            a.project = origin["project"]
            a.source = f'ingest:{a.source_id}@{a.fingerprint} [[{origin["path"]}]]'
        res = log_daily_progress(
            a.title,
            summary=a.summary,
            project=a.project,
            workspace=a.workspace,
            status=a.status,
            agent=a.agent,
            source=a.source,
            key=a.key,
            date=a.date,
            memory_repo=a.memory_repo,
        )
        if a.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            print(f"logged -> {res['path']}\n  {res['entry']}")
        return 0
    if action == "show":
        p = argparse.ArgumentParser(prog="amem daily show")
        p.add_argument("--date")
        p.add_argument("--memory-repo")
        p.add_argument("--json", action="store_true")
        a = p.parse_args(rest)
        path = daily_note_path(a.date, memory_repo=a.memory_repo)
        exists = path.is_file()
        content = path.read_text(encoding="utf-8") if exists else ""
        if a.json:
            print(json.dumps({"path": str(path), "exists": exists, "content": content}, ensure_ascii=False))
        elif not exists:
            print(f"暂无日志: {path}")
        else:
            print(content, end="" if content.endswith("\n") else "\n")
        return 0
    print("usage: amem daily log|show ...", file=sys.stderr)
    return 2


def _cmd_remember(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="amem remember")
    p.add_argument("--title", required=True)
    p.add_argument("--summary", required=True)
    p.add_argument("--topic")
    p.add_argument("--section", help="按功能模块写入指定二级标题（## 功能模块）")
    p.add_argument("--before", help="可选：被纠正前的旧认知，用于记录认知纠偏")
    p.add_argument("--workspace")
    p.add_argument("--scope")
    p.add_argument("--agent", default="antigravity")
    p.add_argument("--source")
    p.add_argument("--body")
    p.add_argument("--body-file")
    p.add_argument("--key")
    p.add_argument("--memory-repo")
    p.add_argument("--commit", action="store_true")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    body = Path(a.body_file).expanduser().read_text(encoding="utf-8") if a.body_file else a.body
    from amem.candidate_stage import stage_legacy_note
    res = stage_legacy_note(
        title=a.title, summary=a.summary,
        kind="remember", topic=a.topic,
        section=a.section,
        before=a.before,
        workspace=a.workspace,
        scope=a.scope,
        agent=a.agent,
        source=a.source,
        body=body,
        key=a.key,
        memory_repo=a.memory_repo,
        commit=a.commit,
    )
    if a.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(f"待考试 · {res['candidate_id']}（未入正式库）")
    return 0


def _cmd_learn(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="amem learn")
    p.add_argument("--title", required=True)
    p.add_argument("--summary", required=True, help="学到的新结论或纠正后的做法")
    p.add_argument("--before", help="原认知/踩坑前的误解（可选）")
    p.add_argument("--section", default="工程实践与协作纠偏", help="learnings.md 中的二级分类")
    p.add_argument("--project", help="关联项目名（用于 scope 标注）")
    p.add_argument("--source", help="来源（如某次讨论、PR 评审、排查记录）")
    p.add_argument("--agent", default="antigravity")
    p.add_argument("--body")
    p.add_argument("--body-file")
    p.add_argument("--key")
    p.add_argument("--date", help="历史学习记录原日期 YYYY-MM-DD")
    p.add_argument("--memory-repo")
    p.add_argument("--commit", action="store_true")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    body = Path(a.body_file).expanduser().read_text(encoding="utf-8") if a.body_file else a.body
    scope = f"项目 {a.project}" if a.project else "跨项目通用"
    from amem.candidate_stage import stage_legacy_note
    res = stage_legacy_note(
        title=a.title, summary=a.summary,
        kind="learn", project=a.project,
        section=a.section,
        before=a.before,
        scope=scope,
        agent=a.agent,
        source=a.source,
        body=body,
        key=a.key,
        date=a.date,
        memory_repo=a.memory_repo,
        commit=a.commit,
    )
    if a.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(f"待考试 · {res['candidate_id']}（未入正式库）")
    return 0


def _cmd_promote(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="amem promote")
    p.add_argument("note_ref")
    p.add_argument("--summary")
    p.add_argument("--topic")
    p.add_argument("--scope")
    p.add_argument("--memory-repo")
    p.add_argument("--commit", action="store_true")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    from amem.candidate_stage import stage_promotion
    res = stage_promotion(
        a.note_ref,
        summary=a.summary,
        topic=a.topic,
        scope=a.scope,
        memory_repo=a.memory_repo,
        commit=a.commit,
    )
    if a.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(f"待考试 · {res['candidate_id']}（未入正式库）")
    return 0


def _cmd_search(argv: list[str]) -> int:
    from amem.query_history import list_history, record
    from amem.store import resolve_memory_repo

    if argv[:1] == ["history"]:
        p = argparse.ArgumentParser(prog="amem search history", description="只读查看本机的检索记录")
        p.add_argument("--limit", type=int, default=15)
        p.add_argument("--project", default="")
        p.add_argument("--memory-repo")
        p.add_argument("--json", action="store_true")
        args = p.parse_args(argv[1:])
        result = list_history(resolve_memory_repo(args.memory_repo), project=args.project, limit=args.limit)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            for row in result["entries"]:
                print(f'{row["recorded_at"]} [{row["command"]}/{row["scope"]}] '
                      f'{row["project"] or "-"} · {row["hits"]} 条 · {row["query"]}')
            if not result["available"]:
                print("检索历史不可用；没有修改记录。")
            elif not result["entries"]:
                print("暂无检索历史。")
        return 0

    p = argparse.ArgumentParser(prog="amem search")
    p.add_argument("query", nargs="*")
    p.add_argument("--scope", default="all", choices=("all", "docs", "memory", "daily", "sessions", "history", "tasks"))
    p.add_argument("--workspace", default="")
    p.add_argument("--tag", "--tags", dest="tags", action="append", default=[],
                   help="正式知识标签；可重复或逗号分隔，多标签取 AND")
    p.add_argument("--date", default="", help="按证据来源日期筛选（YYYY-MM-DD，仅 all/memory 已核验证据）")
    p.add_argument("--limit", type=int, default=15)
    p.add_argument("--memory-repo")
    p.add_argument("--no-history", action="store_true", help="不记录本次查询")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    try:
        res = search_memory(
            query=" ".join(a.query),
            workspace=a.workspace,
            scope=a.scope,
            limit=max(1, min(a.limit, 50)),
            memory_repo=a.memory_repo,
            tags=a.tags,
            ranked=True,
            source_day=a.date,
        )
    except ValueError as exc:
        p.error(str(exc))
    record(res["memory_repo"], command="search", query=" ".join(a.query), project=a.workspace,
           scope=res["scope"], hits=res["count"], disabled=a.no_history)
    from amem.usage_metrics import record as record_usage
    record_usage(res["memory_repo"], entrypoint=ENTRY_CLI_SEARCH,
                 hits=res["count"], disabled=a.no_history)
    if a.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        for item in res["entries"]:
            print(f"[{item['kind']}] {item['entry']}")
    return 0


def _cmd_docs(argv: list[str]) -> int:
    from amem.docs_index import DOC_KINDS, DOC_ROLES, register_doc, search_docs, sync_docs_from_history

    usage = (
        "usage: amem docs add --title TITLE --location URL_OR_PATH [--role output|prd|ref] [--body TEXT] ... | "
        "amem docs search [QUERY] ... | amem docs list ... | amem docs sync [--json]"
    )
    if not argv or argv[0] in {"-h", "--help"}:
        print(usage, file=sys.stderr)
        return 2 if not argv else 0
    action, rest = argv[0], argv[1:]
    if action == "add":
        p = argparse.ArgumentParser(prog="amem docs add")
        p.add_argument("--title", required=True)
        p.add_argument("--location", required=True)
        p.add_argument("--kind", default="auto", choices=("auto", *DOC_KINDS))
        p.add_argument("--role", default="output", choices=DOC_ROLES)
        p.add_argument("--summary", default="")
        p.add_argument("--body", default="")
        p.add_argument("--body-file")
        p.add_argument("--aliases", default="")
        p.add_argument("--project")
        p.add_argument("--workspace")
        p.add_argument("--source")
        p.add_argument("--extra-link", dest="extra_links", action="append", default=[])
        p.add_argument("--key")
        p.add_argument("--agent", default="antigravity")
        p.add_argument("--memory-repo")
        p.add_argument("--commit", action="store_true")
        p.add_argument("--json", action="store_true")
        a = p.parse_args(rest)
        body = Path(a.body_file).expanduser().read_text(encoding="utf-8") if a.body_file else (a.body or None)
        res = register_doc(
            a.title,
            a.location,
            kind=a.kind,
            role=a.role,
            summary=a.summary,
            body=body,
            aliases=a.aliases,
            project=a.project,
            workspace=a.workspace,
            source=a.source,
            extra_links=a.extra_links or None,
            key=a.key,
            agent=a.agent,
            memory_repo=a.memory_repo,
            commit=a.commit,
        )
        if a.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            verb = "updated" if res["updated_existing"] else "indexed"
            print(f"{verb} -> {res['index_path']}\n  {res['entry']}")
            if res.get("note_path"):
                print(f"  note -> {res['note_path']}")
        return 0
    if action in {"search", "list", "ls"}:
        p = argparse.ArgumentParser(prog=f"amem docs {action}")
        if action == "search":
            p.add_argument("query", nargs="*")
        p.add_argument("--kind", default="all")
        p.add_argument("--role", default="all")
        p.add_argument("--project", default="")
        p.add_argument("--limit", type=int, default=30)
        p.add_argument("--memory-repo")
        p.add_argument("--json", action="store_true")
        a = p.parse_args(rest)
        query = " ".join(getattr(a, "query", [])) if action == "search" else ""
        res = search_docs(
            query=query,
            kind=a.kind,
            role=a.role,
            project=a.project,
            limit=max(1, min(a.limit, 100)),
            memory_repo=a.memory_repo,
        )
        if a.json:
            print(json.dumps(res, ensure_ascii=False))
        elif not res["entries"]:
            print("未匹配到已登记文档")
        else:
            for item in res["entries"]:
                print(item["entry"])
        return 0
    if action == "sync":
        p = argparse.ArgumentParser(prog="amem docs sync")
        p.add_argument("--memory-repo")
        p.add_argument("--json", action="store_true")
        a = p.parse_args(rest)
        res = sync_docs_from_history(memory_repo=a.memory_repo)
        if a.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            print(f"synced docs -> {res['index_path']} (+{res['added']})")
        return 0
    print(usage, file=sys.stderr)
    return 2


def _cmd_history(argv: list[str]) -> int:
    if not argv or argv[0] != "sync":
        print("usage: amem history sync [--sources ...] [--since YYYY-MM-DD] [--memory-repo DIR] [--json]", file=sys.stderr)
        return 2
    p = argparse.ArgumentParser(prog="amem history sync")
    p.add_argument("--sources", default=",".join(ALL_SOURCES))
    p.add_argument("--since")
    p.add_argument("--memory-repo")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv[1:])
    sources = [part.strip() for part in a.sources.split(",") if part.strip()]
    res = sync_history(sources=sources, since=a.since, memory_repo=a.memory_repo)
    if a.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(f"synced history -> {res['history_index']}")
        for src, cnt in res["counts"].items():
            print(f"  {src}: {cnt}")
        print(f"  days updated: {len(res['days_updated'])}")
    return 0


def _cmd_git_report(argv: list[str]) -> int:
    from amem.git_stats import collect_git_report, render_git_section
    from amem.store import _today_str

    p = argparse.ArgumentParser(prog="amem git-report")
    p.add_argument("--date", help="YYYY-MM-DD (default: today)")
    p.add_argument("--repo", action="append", default=[], help="git workspace path (repeatable; defaults to cwd)")
    p.add_argument("--include-uncommitted", action="store_true", help="include current uncommitted diffstat")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    day = _today_str(a.date)
    repos = a.repo or [str(Path.cwd())]
    reports = collect_git_report(repos, day, include_uncommitted=True if a.include_uncommitted else None)
    if a.json:
        print(json.dumps({"date": day, "repos": reports}, ensure_ascii=False))
        return 0
    rendered = render_git_section(reports)
    print(rendered if rendered else f"({day} 无代码改动或提交)")
    return 0


def _cmd_hook(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="amem hook")
    p.add_argument("kind", choices=("antigravity-stop", "claude-stop", "codex-notify"))
    p.add_argument("--memory-repo")
    p.add_argument("payload", nargs="?")
    a = p.parse_args(argv)
    raw = a.payload if a.payload is not None else ("" if sys.stdin.isatty() else sys.stdin.read())
    res = handle_agent_hook(a.kind, raw, memory_repo=a.memory_repo)
    print(json.dumps(res, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------------------
# 命令表：CLI 的单一事实来源。
# 帮助分组、一行摘要与运行时分发全部从这里派生，新增命令只加一行声明，
# 避免手写 USAGE 与 if 分发链各自漂移（历史上有过帮助列了命令但分发漏掉）。
# ---------------------------------------------------------------------------

from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Command:
    """一个可分发 CLI 子命令。

    name 是 argv[0] 分发键；label 是帮助里展示的写法（可带子命令提示）。
    """

    name: str
    usage: str
    handler: Callable[[list[str]], int]
    label: str = ""
    note: str = ""


def _run_setup(argv: list[str]) -> int:
    from amem.setup import main as setup_main

    return setup_main(argv)


def _run_mcp(argv: list[str]) -> int:
    from amem.mcp_server import main as mcp_main

    return mcp_main(argv)


def _run_chat(argv: list[str]) -> int:
    from amem.chat import main as chat_main

    return chat_main(argv)


def _run_conflicts(argv: list[str]) -> int:
    from amem.conflicts import cli as conflicts_cli

    return conflicts_cli(argv)


def _run_evolution(argv: list[str]) -> int:
    from amem.evolution import cli
    return cli(argv)


def _run_exam(argv: list[str]) -> int:
    from amem.exam_cli import main as exam_main

    return exam_main(argv)


def _run_lock(argv: list[str]) -> int:
    from amem.lock import main as lock_main

    return lock_main(argv)


def _run_knowledge(command: str) -> Callable[[list[str]], int]:
    def handler(argv: list[str]) -> int:
        return _cmd_knowledge(command, argv)

    return handler


_COMMAND_GROUPS: tuple[tuple[str, tuple[Command, ...]], ...] = (
    (
        "一、交资料与结构化记录",
        (
            Command("ingest", "原始文件脱敏后暂存，加入待提炼队列；不直接入库", _run_knowledge("ingest")),
            Command(
                "submit",
                "提交带证据引用的结构化记录（daily/doc/learn/remember）",
                _cmd_submit,
                note="日报和资产事实直写；推断性记录保留来源与核验状态",
            ),
            Command("history", "sync 归档各 Agent 对话、Git 统计与 TB 流水线产物", _cmd_history),
        ),
    ),
    (
        "二、队列、提炼与复核",
        (
            Command("status", "只读查看归档、待提炼和整理状态", _cmd_status),
            Command("distill", "提炼可追溯证据，不要求先认证", _run_knowledge("distill")),
            Command("index", "rebuild/sync/status 维护本地证据及可选 ES 索引", _cmd_index),
            Command("evolution", "检查来源分歧、登记转变节点及人工确认", _run_evolution),
            Command("certify", "list/run/show/recheck/batch 核对证据，认证只加分", _run_exam),
            Command("exam", "证据认证的兼容命令", _run_exam),
            Command("conflicts", "list / show 编号 / resolve 编号 old|new|both 查看或裁决知识冲突", _run_conflicts),
        ),
    ),
    (
        "三、事实记录与知识候选（兼容命令）",
        (
            Command("daily", "log 写入或更新进展；show 查看日报", _cmd_daily),
            Command("docs", "add/search/list/sync 管理横向文档和索引", _cmd_docs),
            Command("remember", "记录带证据的项目知识", _cmd_remember),
            Command("learn", "记录带证据的认知纠偏", _cmd_learn),
            Command("promote", "把历史或任务摘要送入预备库", _cmd_promote),
        ),
    ),
    (
        "四、查询与问答",
        (
            Command("search", "检索 docs / memory / daily / sessions / history / tasks", _cmd_search),
            Command("ask", "默认由模型理解提问并作答；--no-llm 只返回本地证据", _run_knowledge("ask")),
            Command("chat", "进入多轮记忆问答终端", _run_chat),
            Command("git-report", "查看指定仓库某天的 Git 提交和未提交改动", _cmd_git_report),
        ),
    ),
    (
        "五、写入锁与 Agent 集成",
        (
            Command("setup", "[llm|es] 交互配置模型或本机 ES；不联网测试", _run_setup),
            Command("lock", "status / check 检查写入锁；其他子命令供维护", _run_lock),
            Command("mcp", "启动供 Agent 挂载的 stdio MCP Server", _run_mcp),
            Command("hook", "处理 Agent 结束钩子", _cmd_hook),
        ),
    ),
)

_COMMAND_INDEX: dict[str, Command] = {
    command.name: command for _, commands in _COMMAND_GROUPS for command in commands
}

_MULTI_VERB_ALIASES = ("log", "show", "add", "search", "list", "sync", "chats")


def _render_usage(groups: tuple[tuple[str, tuple[Command, ...]], ...] = _COMMAND_GROUPS) -> str:
    lines = [
        "amem - 个人记忆体外扩展（跨 Agent Obsidian 知识库 CLI，默认仓库 ~/agent-memory）",
        "",
    ]
    for title, commands in groups:
        lines.append(f"【{title}】")
        for command in commands:
            if command.name in {"history", "exam", "promote"}:
                continue  # Preserve scheduled archival compatibility.
            label = f"amem {command.label or command.name}"
            lines.append(f"  {label:22}{command.usage}")
            if command.note:
                lines.append(f"  {'':22}{command.note}")
        lines.append("")
    lines.extend(
        [
            "  amem help [子命令]     查看中文总览或指定子命令的详细用法与示例（如：amem help ingest）",
            "  amem version           显示当前版本号",
            "",
            "提示：所有写入均自动脱敏；常用参数均支持 --memory-repo DIR 与 --json。",
            "锁只保护受管文件的写入与提交；通过写入校验不等于知识已认证。",
        ]
    )
    return "\n".join(lines) + "\n"


USAGE = _render_usage()


def _command_help(name: str) -> str | None:
    if name == "history":
        return "历史归档由后台任务自动执行；日常无需手动同步。用 amem status 查看归档状态。\n"
    detail = SUBCOMMAND_HELP.get(name)
    if detail:
        return detail
    command = _COMMAND_INDEX.get(name)
    if command is None:
        return None
    return f"amem {name} - {command.usage}\n\n用法：\n  amem {name} [--memory-repo DIR] [--json]\n"
