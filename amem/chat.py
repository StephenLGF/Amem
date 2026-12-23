"""Interactive and piped, context-aware conversations over amem's query path."""

from __future__ import annotations

import argparse
import json
import sys
from collections import deque
from pathlib import Path
from typing import TextIO

from amem.knowledge import answer
from amem.redact import redact_text
from amem.store import resolve_memory_repo
from amem.usage_metrics import ENTRY_CHAT, record as record_usage

HELP = "/reset 清除当前对话，/exit 退出，/help 查看命令"


def _render(result: dict, output: TextIO) -> None:
    if result.get("answer"):
        print(result["answer"], file=output)
        if result.get("mode") == "scoped_read_fallback":
            for item in result.get("evidence", []):
                print(f"  [{item['id']}] {item['source']}", file=output)
                print(f"      {item.get('quote') or item.get('text', '')}", file=output)
            return
        citations = set(result.get("citations", []))
        selected = [item for item in result["evidence"] if item["id"] in citations]
        if selected:
            print("引用", file=output)
            for source in dict.fromkeys(item["source"] for item in selected):
                indexes = ", ".join(str(item["id"]) for item in selected if item["source"] == source)
                print(f"  [{indexes}] {source}", file=output)
    else:
        evidence = result["evidence"]
        if evidence:
            print("找到以下资料", file=output)
            for item in evidence[:3]:
                excerpt = " ".join(item.get("text", "").split())
                preview = excerpt if len(excerpt) <= 200 else excerpt[:199] + "…"
                print(f"  [{item['id']}] {item['source']} · {preview}", file=output)
        else:
            print(result.get("answer") or "当前知识库里没有查到足以回答的资料。可以补充项目名、功能名或关键词。", file=output)
    for error in result["errors"]:
        print(f"本轮查询提示 · {error}", file=output)


def converse(*, repo: Path, project: str, limit: int, stream: TextIO, output: TextIO,
             interactive: bool = False, json_output: bool = False, use_model: bool = True,
             prefer_local_daily: bool = False, code_repo: str = "", document: str = "",
             record_history: bool = True) -> None:
    turns: deque[dict[str, str]] = deque(maxlen=6)
    if interactive and not json_output:
        print("amem 对话 · " + HELP, file=output)
    while True:
        if interactive and not json_output:
            print("你 › ", end="", file=output, flush=True)
        line = stream.readline()
        if not line:
            return
        question = line.strip()
        if not question:
            continue
        if question in {"/exit", "/quit"}:
            return
        if question == "/reset":
            turns.clear()
            if not json_output:
                print("已清除本次对话上下文。", file=output)
            continue
        if question == "/help":
            if not json_output:
                print(HELP, file=output)
            continue
        result = answer(question, repo=repo, project=project, limit=limit, context=list(turns),
                        use_model=use_model, prefer_local_daily=prefer_local_daily, auto_acquire=False,
                        code_repo=code_repo, document=document, user_supplied_source=True)
        evidence = result.get("evidence")
        record_usage(repo, entrypoint=ENTRY_CHAT,
                     hits=len(evidence) if isinstance(evidence, list) else 0,
                     disabled=not record_history)
        turns.append({"question": redact_text(question)[:1200], "answer": result.get("answer", "")[:1200]})
        if json_output:
            print(json.dumps(result, ensure_ascii=False), file=output)
        else:
            _render(result, output)
        output.flush()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="amem chat", description="连续查询记忆，默认使用已配置模型（含日报）；可在缺证时只读指定代码或需求/设计资料，不自动入库")
    parser.add_argument("--memory-repo")
    parser.add_argument("--project", default="", help="限定查询项目")
    parser.add_argument("--limit", type=int, default=8, help="每轮最多使用的证据数")
    parser.add_argument("--json", action="store_true", help="每轮输出一行 JSON")
    parser.add_argument("--no-history", action="store_true", help="不记录本轮检索的用量计数")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--repo", default="", help="库内缺证时只读本地 Git 根目录中的代码")
    source.add_argument("--doc", default="", help="库内缺证时只读指定的一篇需求或设计文档")
    model = parser.add_mutually_exclusive_group()
    model.add_argument("--llm", action="store_true", help=argparse.SUPPRESS)
    model.add_argument("--no-llm", action="store_true", help="只做本地检索和摘要")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 30:
        parser.error("--limit 取值 1–30")
    try:
        converse(repo=resolve_memory_repo(args.memory_repo), project=args.project, limit=args.limit,
                 stream=sys.stdin, output=sys.stdout, interactive=sys.stdin.isatty(), json_output=args.json,
                 use_model=not args.no_llm,
                 code_repo=args.repo, document=args.doc,
                 record_history=not args.no_history)
    except KeyboardInterrupt:
        return 130
    return 0
