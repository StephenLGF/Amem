"""CLI entry point for standalone cross-agent Obsidian shared memory (amem)."""

from __future__ import annotations

import argparse
import json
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

USAGE = """amem - 个人记忆体外扩展（跨 Agent Obsidian 知识库 CLI，默认仓库 ~/agent-memory）

【零、Agent 统一写入（推荐）】
  amem submit          从 JSON 文件或 stdin 提交一条带证据的记忆（daily/doc/learn/remember）
                       共享 schema 校验，校验通过后复用现有存储；合法提交按稳定 key 原地更新
                       用法：amem submit --file PATH|- [--json] [--memory-repo DIR]
                       示例：amem submit --file payload.json --json
                       （兼容入口 amem daily log / docs add / remember / learn 继续保留，供历史自动化调用）

【一、日常记录与检索（看了什么 / 做了什么 / 学会了什么）】
  amem daily log       记录或按 --key 原地更新今日进展/里程碑/阻塞项到 daily/YYYY-MM-DD.md
  amem daily show      查看指定日期（默认今天）的日报全景
  amem docs add        登记产出文档/表格/PR（--role output）或外部 PRD/参考要点（--role prd|ref --body ...）
  amem docs search     秒查跨项目文档、飞书表格、PRD 要点（穿透 docs/refs/）与 PR 链接
  amem docs list       按类型（--kind）或角色（--role）列出已登记文档
  amem docs sync       从历史对话 history/ 中补扫未登记的飞书与 PR 链接
  amem remember        按功能模块（--section）写入或原地更新项目常青知识 projects/<repo>.md
  amem learn           记录讨论/评审/排查中纠正的认知（--before 原认知 → --summary 纠正后）到 learnings.md
  amem promote         将某条 TB 任务或历史会话笔记提炼沉淀进长期记忆
  amem search          全库检索（docs / memory / daily / sessions / history / tasks）
  amem git-report      统计指定仓库某天的精确 commit 明细、增删行数与未提交改动

【二、自动采集与增量同步】
  amem history sync    增量清洗归档 Antigravity/Codex/Claude/Cursor/DSH/OpenClaw/TB 对话、Git 统计与 TB 流水线报告产物
  amem feishu chats    列出当前 lark-cli 用户身份加入的全部飞书群（按最近活跃排序）
  amem feishu sync     按群游标同步文档/PR、@我、需求/代码讨论与决策，支持 --dry-run / --links-only

【三、知识提炼与问答】
  amem ingest          导入本地文件（脱敏写入 sessions/inputs/）并加入待提炼队列
  amem distill         用模型将待提炼队列（对话/TB 流水线产物/导入资料）提炼为带原文证据的知识条目
  amem ask             基于提炼知识库 + 可选实证（Git/PR/卡片）回答问题
  amem chat            进入多轮交互式记忆问答终端

【四、Agent 集成与帮助】
  amem mcp             启动独立 stdio MCP Server（供 Antigravity / Codex / Claude / DSH 挂载）
  amem hook            处理各 Agent 结束钩子（antigravity-stop / claude-stop / codex-notify）
  amem status          只读查看归档与知识整理状态（不初始化数据库、不调用模型）
  amem help [子命令]   查看中文总览或指定子命令的详细用法与示例（如：amem help feishu）
  amem version         显示当前版本号

提示：所有写入均自动脱敏；常用参数均支持 --memory-repo DIR 与 --json。
"""

SUBCOMMAND_HELP: dict[str, str] = {
    "submit": """amem submit - Agent 统一结构化提交入口（推荐；共享 schema + 校验后复用现有存储）

用法：
  amem submit --file PATH|- [--json] [--memory-repo DIR]
  amem submit --help

说明：
  - JSON 对象必填 kind/agent/project/key/title/summary/evidence，其中 kind 为 daily|doc|learn|remember。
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
    "search": """amem search - 全库检索（优先命中 docs/INDEX.md 与项目知识库）

用法：
  amem search [关键词] [--scope all|docs|memory|daily|sessions|history|tasks] [--workspace 项目] [--limit N] [--json]
""",
    "git-report": """amem git-report - 精确统计某日 Git 提交（SHA/主题/文件/增删行数）与未提交改动

用法：
  amem git-report [--date YYYY-MM-DD] [--repo 仓库路径 ...] [--include-uncommitted] [--json]
""",
    "history": """amem history - 清洗归档本机各 AI 会话、Git 统计与 TB 任务/流水线产物

用法：
  amem history sync [--sources antigravity,codex,claude,cursor,dsh,openclaw,tb] [--since YYYY-MM-DD] [--memory-repo DIR] [--json]
""",
    "feishu": """amem feishu - 基于 lark-cli 用户身份的飞书群增量同步（自动发现新群、按群维护游标）

用法：
  amem feishu chats [--exclude-muted] [--json]
  amem feishu sync [--since YYYY-MM-DD|7d|90d|24h] [--chat 群名或ID ...] [--exclude-muted]
                   [--links-only] [--max-chats N] [--dry-run] [--memory-repo DIR] [--json]

说明：
  - 游标文件：~/Library/Application Support/amem/feishu-sync-state.json
  - 过滤配置：~/Library/Application Support/amem/feishu-chats.json（ignore_chat_ids / chat_projects 等）
  - 落盘位置：原始去噪线索 -> inbox/feishu/YYYY-MM-DD.md；文档/PR 链接 -> docs/INDEX.md；群动态 -> daily/YYYY-MM-DD.md

示例：
  amem feishu chats
  amem feishu sync --since 7d --dry-run
  amem feishu sync --chat 大疆交付群 --since 90d --links-only
""",
    "ingest": """amem ingest - 导入本地文档（脱敏落 sessions/inputs/）并加入 distill 待提炼队列

用法：
  amem ingest FILE_PATH [--project 项目] [--memory-repo DIR] [--json]
""",
    "distill": """amem distill - 将待提炼队列中的资料提炼为带原文证据的知识条目（knowledge/extracted/ + FTS5）

用法：
  amem distill [--limit N] [--project 项目] [--status] [--memory-repo DIR] [--json]
""",
    "ask": """amem ask - 基于知识库与可选实时证据（Git/PR/卡片）回答问题

用法：
  amem ask "问题" [--keywords 关键词] [--project 项目] [--llm | --no-llm]
           [--repo 目录 --commit SHA --branch 分支] [--pr 编号 --pr-repo 仓库] [--card 卡片KEY] [--json]
""",
    "chat": """amem chat - 多轮交互式记忆问答终端

用法：
  amem chat [--project 项目] [--limit N] [--memory-repo DIR] [--llm | --no-llm] [--json]
""",
    "status": """amem status - 只读查看归档同步与知识整理运行状态

用法：
  amem status [--memory-repo DIR] [--json]

说明：
  - 读取本机归档/整理状态，并以只读 SQLite 实时计算待提炼数量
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
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in {"-h", "--help", "help"}:
        if len(argv) >= 2 and argv[0] == "help":
            target = argv[1].strip().lower()
            if target in SUBCOMMAND_HELP:
                print(SUBCOMMAND_HELP[target], end="")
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
    try:
        if cmd == "mcp":
            from amem.mcp_server import main as mcp_main

            return mcp_main(rest)
        if cmd == "chat":
            from amem.chat import main as chat_main

            return chat_main(rest)
        if cmd == "status":
            return _cmd_status(rest)
        if cmd == "submit":
            return _cmd_submit(rest)
        if cmd in {"ingest", "distill", "ask"}:
            return _cmd_knowledge(cmd, rest)
        if cmd == "daily":
            return _cmd_daily(rest)
        if cmd == "remember":
            return _cmd_remember(rest)
        if cmd == "learn":
            return _cmd_learn(rest)
        if cmd == "promote":
            return _cmd_promote(rest)
        if cmd == "search":
            return _cmd_search(rest)
        if cmd == "docs":
            return _cmd_docs(rest)
        if cmd == "history":
            return _cmd_history(rest)
        if cmd == "feishu":
            return _cmd_feishu(rest)
        if cmd == "git-report":
            return _cmd_git_report(rest)
        if cmd == "hook":
            return _cmd_hook(rest)
        print(f"unknown command: {cmd}\n", file=sys.stderr)
        print(USAGE, end="", file=sys.stderr)
        return 2
    except (ValueError, FileNotFoundError, OSError, RuntimeError) as exc:
        print(f"amem: {exc}", file=sys.stderr)
        return 1


def _cmd_status(argv: list[str]) -> int:
    from amem.health import read_status
    from amem.store import resolve_memory_repo

    parser = argparse.ArgumentParser(
        prog="amem status",
        description="只读查看归档同步与知识整理状态；不初始化数据库、不联网、不调用模型。",
    )
    parser.add_argument("--memory-repo", help="记忆仓库目录（默认与全局配置一致）")
    parser.add_argument("--json", action="store_true", help="输出白名单字段的 JSON")
    args = parser.parse_args(argv)
    result = read_status(resolve_memory_repo(args.memory_repo))
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
        return 0
    def display(value: object) -> str:
        return "null" if value is None else str(value)

    archive, extraction = result["archive"], result["extraction"]
    print("归档同步：")
    print(f"  最后成功：{display(archive['last_success'])}")
    print(f"  清洗后端：{display(archive['cleanup_backend'])}")
    print("知识整理：")
    print(f"  提炼后端：{display(extraction['distill_backend'])}")
    print(f"  每日待提炼：{display(extraction['daily_pending'])}")
    print(f"  历史待提炼：{display(extraction['historical_pending'])}")
    print(f"  上次失败数：{display(extraction['error_count'])}")
    return 0


def _cmd_submit(argv: list[str]) -> int:
    from amem.submission import SubmissionError, example_for, submit_memory

    p = argparse.ArgumentParser(
        prog="amem submit",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Agent 统一结构化提交入口：读取一个 JSON 对象，先做共享 schema 校验，"
            "再复用 daily/docs/memory 现有存储。校验失败不会写入任何文件。"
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


def _cmd_knowledge(command: str, argv: list[str]) -> int:
    from amem.knowledge import answer, distill, ingest_file, queue_status
    from amem.live_evidence import collect_live
    from amem.store import resolve_memory_repo

    parser = argparse.ArgumentParser(prog=f"amem {command}")
    parser.add_argument("--memory-repo")
    parser.add_argument("--project", default="")
    parser.add_argument("--json", action="store_true")
    if command == "ingest":
        parser.add_argument("path", type=Path)
    else:
        parser.add_argument("--limit", type=int, default=3 if command == "distill" else 8)
    if command == "distill":
        parser.add_argument("--status", action="store_true")
    if command == "ask":
        parser.add_argument("query")
        model = parser.add_mutually_exclusive_group()
        model.add_argument("--llm", action="store_true", help="让模型自主检索和整理")
        model.add_argument("--no-llm", action="store_true", help="只做本地检索和摘要（默认）")
        for option in ("keywords", "repo", "commit", "branch", "pr", "pr-repo", "card", "profile"):
            parser.add_argument("--" + option, default="")
    args = parser.parse_args(argv)
    repo = resolve_memory_repo(args.memory_repo)
    if command != "ingest" and not 1 <= args.limit <= 30:
        parser.error("--limit 取值 1–30")
    if command == "ingest":
        result = ingest_file(args.path, args.project, repo)
    elif command == "distill":
        result = queue_status(repo, args.project, args.limit) if args.status else distill(repo, args.limit, args.project)
    else:
        live = collect_live(repo=args.repo, commit=args.commit, branch=args.branch, pr=args.pr,
                           pr_repo=args.pr_repo, card=args.card, profile=args.profile)
        result = answer(args.query, repo=repo, keywords=args.keywords, project=args.project,
                        limit=args.limit, use_model=args.llm, live=live)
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
        p.add_argument("--key")
        p.add_argument("--date")
        p.add_argument("--memory-repo")
        p.add_argument("--json", action="store_true")
        a = p.parse_args(rest)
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
    res = remember_fact(
        a.title,
        a.summary,
        topic=a.topic,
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
        print(f"saved -> {res['topic_path']}\n  {res['entry']}")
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
    res = remember_fact(
        a.title,
        a.summary,
        topic="learnings",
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
        print(f"learned -> {res['topic_path']}\n  {res['entry']}")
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
    res = promote_note(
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
        print(f"promoted -> {res['topic_path']}\n  {res['entry']}")
    return 0


def _cmd_search(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="amem search")
    p.add_argument("query", nargs="*")
    p.add_argument("--scope", default="all", choices=("all", "docs", "memory", "daily", "sessions", "history", "tasks"))
    p.add_argument("--workspace", default="")
    p.add_argument("--limit", type=int, default=15)
    p.add_argument("--memory-repo")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    res = search_memory(
        query=" ".join(a.query),
        workspace=a.workspace,
        scope=a.scope,
        limit=max(1, min(a.limit, 50)),
        memory_repo=a.memory_repo,
    )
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


def _cmd_feishu(argv: list[str]) -> int:
    from amem.feishu import list_joined_chats, sync_feishu_chats

    usage = (
        "usage: amem feishu chats [--exclude-muted] [--json] | "
        "amem feishu sync [--since 7d|YYYY-MM-DD] [--chat ID_OR_NAME ...] [--exclude-muted] [--links-only] [--dry-run] [--json]"
    )
    if not argv or argv[0] in {"-h", "--help"}:
        print(usage, file=sys.stderr)
        return 2 if not argv else 0
    action, rest = argv[0], argv[1:]
    if action == "chats":
        p = argparse.ArgumentParser(prog="amem feishu chats")
        p.add_argument("--exclude-muted", action="store_true")
        p.add_argument("--json", action="store_true")
        a = p.parse_args(rest)
        chats = list_joined_chats(exclude_muted=a.exclude_muted)
        if a.json:
            print(json.dumps({"count": len(chats), "chats": chats}, ensure_ascii=False))
        else:
            print(f"已加入飞书群共 {len(chats)} 个（按最近活跃排序）：")
            for idx, c in enumerate(chats, 1):
                print(f"  {idx:2d}. {c.get('name') or c.get('chat_id')}  ({c.get('chat_id')})")
        return 0
    if action == "sync":
        p = argparse.ArgumentParser(prog="amem feishu sync")
        p.add_argument("--since", help="首次或强制回溯起点：YYYY-MM-DD / 7d / 90d / 24h（首次默认 7d）")
        p.add_argument("--chat", dest="chats", action="append", default=[], help="仅同步匹配的群 ID 或群名子串（可重复）")
        p.add_argument("--exclude-muted", action="store_true", default=None)
        p.add_argument("--links-only", action="store_true", help="仅抽取飞书文档/表格/PR 链接进 docs/INDEX.md，不写 inbox/daily")
        p.add_argument("--max-chats", type=int, default=0)
        p.add_argument("--page-limit", type=int, default=5)
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--memory-repo")
        p.add_argument("--json", action="store_true")
        a = p.parse_args(rest)
        res = sync_feishu_chats(
            since=a.since,
            chat_filters=a.chats or None,
            exclude_muted=a.exclude_muted,
            links_only=a.links_only,
            max_chats=max(0, a.max_chats),
            page_limit=max(1, a.page_limit),
            dry_run=a.dry_run,
            memory_repo=a.memory_repo,
        )
        if a.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            mode = "[DRY-RUN] " if res["dry_run"] else ""
            print(
                f"{mode}飞书群同步：已加入 {res['total_joined_chats']} 群 / 扫描 {res['chats_scanned']} 群 / "
                f"消息 {res['messages_scanned']} 条 / 高信号 {res['signals_matched']} 条 / 新文档链接 {res['docs_added_count']} 个"
            )
            if res["active_chats"]:
                print("  命中高信号的群：")
                for c in res["active_chats"]:
                    print(
                        f"    - {c['name']} ({c['chat_id']}): 信号 {c['signals']} "
                        f"[文档 {c['doc_links']} / @我 {c['mentions']} / 我发言 {c['from_me']}]"
                    )
            if res["docs_added"]:
                print("  新发现文档/PR 链接：")
                for d in res["docs_added"][:15]:
                    print(f"    - [{d['kind']}] {d['title']} -> {d['location']}")
            if res["errors"]:
                print(f"  拉取失败 {len(res['errors'])} 个群（如权限/解散）")
        return 0
    print(usage, file=sys.stderr)
    return 2
