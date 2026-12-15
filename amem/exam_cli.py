"""Command-line orchestration for candidate exams and controlled promotion."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from amem.candidate_exam import list_candidates, run_exam
from amem.candidate_publish import promote_candidate
from amem.candidate_recheck import (
    DEFAULT_BATCH_LIMIT,
    MAX_BATCH_LIMIT,
    recheck_candidate,
    run_due_rechecks,
    run_exam_batch,
    show_candidate,
)
from amem.candidate_stage import AWAITING_EXAM
from amem.store import resolve_memory_repo


def _common(parser: argparse.ArgumentParser, *, nested: bool = False) -> None:
    parser.add_argument(
        "--memory-repo",
        default=argparse.SUPPRESS if nested else None,
        help="记忆仓库目录（默认 AMEM_REPO 或 ~/agent-memory）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS if nested else False,
        help="输出结构化 JSON（失败时也输出状态原因）",
    )


def build_parser() -> argparse.ArgumentParser:
    legacy = os.environ.get("AMEM_LEGACY_EXAM", "").strip() == "1"
    parser = argparse.ArgumentParser(
        prog="amem certify",
        description="可核验的分歧证据认证。认证只加分，不晋级。",
        epilog="旧迁移入口已启用。" if legacy else None,
    )
    _common(parser)
    names = "list,run,show,recheck,batch" + (",promote" if legacy else "")
    commands = parser.add_subparsers(dest="action", required=True, metavar="{" + names + "}")

    listed = commands.add_parser("list", help="列出候选及最新考试状态（只读）")
    _common(listed, nested=True)
    listed.add_argument("--project", default="", help="只列出指定项目")
    listed.add_argument("--status", default=AWAITING_EXAM, help="候选状态筛选，默认 awaiting_exam")
    listed.add_argument("--include-promoted", action="store_true", help="同时包含 promoted/admitted 候选")
    listed.add_argument("--all", action="store_true", help="不按状态筛选（显式查看全部候选）")
    listed.add_argument("--limit", type=int, default=20, help="每页最多 0–500 项，默认 20")
    listed.add_argument("--offset", type=int, default=0, help="跳过前 N 项，默认 0")

    for action, help_text in (
        ("run", "直接依据可信代码或文档认证；默认不调用模型"),
        ("show", "查看证据及历史回执（只读）"),
        ("promote", "显式晋级；事务内复验最新有效通过回执"),
        ("recheck", "重新核对原文和当前证据"),
    ):
        command = commands.add_parser(action, **({"help": help_text} if action != "promote" or legacy else {}))
        _common(command, nested=True)
        command.add_argument("candidate_id", metavar="ID", help="预备候选 ID")
        if action != "show":
            command.add_argument("--project", default="", help="要求候选属于指定项目")
        if action == "promote":
            command.add_argument("--operator", default="local-human", help="仅用于本地审计的操作者标记")
        if action == "recheck":
            command.add_argument("--operator", default="local-recheck", help="仅用于本地撤回审计的操作者标记")
            schedule = command.add_mutually_exclusive_group()
            schedule.add_argument(
                "--every", dest="interval_seconds", type=int, metavar="SECONDS",
                help="本次复考后，将此候选显式加入每 N 秒复考计划" if legacy else argparse.SUPPRESS,
            )
            schedule.add_argument(
                "--no-schedule", dest="disable_schedule", action="store_true",
                help="本次复考后停用该候选的按期复考计划" if legacy else argparse.SUPPRESS,
            )

    batch = commands.add_parser("batch", help="批量核对证据；默认不晋级")
    _common(batch, nested=True)
    batch.add_argument("--project", default="", help="只处理指定项目")
    batch.add_argument(
        "--limit", type=int, default=DEFAULT_BATCH_LIMIT,
        help=f"每轮最多处理数量，1–{MAX_BATCH_LIMIT}，默认 {DEFAULT_BATCH_LIMIT}",
    )
    batch.add_argument(
        "--auto-promote", action="store_true",
        help="仅对本轮新产生且仍最新有效的通过回执尝试受控晋级；冲突仍会拒绝" if legacy else argparse.SUPPRESS,
    )
    batch.add_argument(
        "--due-only", action="store_true",
        help="只处理逐项登记且已到期的复考计划；不扫描旧历史、不自动晋级" if legacy else argparse.SUPPRESS,
    )
    batch.add_argument("--operator", default="local-exam-batch", help="仅用于本地审计的操作者标记")
    return parser


def _json_print(result: dict) -> None:
    print(json.dumps(result, ensure_ascii=False))


def _print_candidate(item: dict) -> None:
    reason = item.get("latest_reason") or item.get("review_reason") or "-"
    outcome = item.get("queue_state") or item.get("latest_outcome") or "not_examined"
    print(
        f"{item['id']}  {item.get('status', '-')}  {outcome}  "
        f"project={item.get('project') or '-'}  reason={reason}"
    )


def _print_result(action: str, result: dict) -> None:
    if action == "list":
        if not result["candidates"]:
            print("没有匹配候选。")
        for item in result["candidates"]:
            _print_candidate(item)
        print(f"本页 {result['count']} 项，共 {result['total']} 项（offset={result['offset']}）；仅查询元数据，不核验原文、不晋级。")
        return
    if action == "show":
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if action in {"batch", "recheck_due"} or "results" in result:
        for item in result.get("results", []):
            reason = item.get("reason") or "-"
            disposition = (
                f"publication={item.get('publication_after') or '-'}"
                if item.get("recheck_outcome")
                else f"promoted={bool(item.get('promoted'))}"
            )
            print(
                f"{item.get('candidate_id')}  outcome={item.get('outcome')}  "
                f"passed={bool(item.get('passed'))}  {disposition}  reason={reason}"
            )
            if item.get("recheck_outcome"):
                print(f"  recheck={item['recheck_outcome']}  isolated={bool(item.get('isolated'))}")
        print(
            f"selected={result.get('selected', 0)} passed={result.get('passed', 0)} "
            f"failed={result.get('failed', 0)} auto_promote={bool(result.get('auto_promote'))} "
            f"reason={result.get('reason')}"
        )
        return
    print(
        f"{result.get('candidate_id')}  outcome={result.get('outcome', '-')}  "
        f"receipt={result.get('receipt_id', '-')}  reason={result.get('reason', '-') or '-'}"
    )
    if action == "recheck":
        print(
            f"  recheck={result.get('recheck_outcome')}  "
            f"temporary_model_failure={bool(result.get('temporary_model_failure'))}  "
            f"isolated={bool(result.get('isolated'))}  "
            f"fact_deleted={bool(result.get('fact_deleted'))}"
        )
    if action == "promote":
        print(
            f"  promoted={bool(result.get('promoted'))}  idempotent={bool(result.get('idempotent'))}  "
            f"fact={result.get('fact_id', '-')}  audit={result.get('audit_id', '-')}"
        )
    else:
        print(f"  formal_written={bool(result.get('formal_written'))}（考试/复考不会自动晋级）")


def _success(action: str, result: dict) -> bool:
    if action in {"list", "show"}:
        return True
    if action == "promote":
        return bool(result.get("promoted"))
    if action in {"batch", "recheck_due"}:
        return bool(result.get("ok"))
    return bool(result.get("passed"))


def main(argv=None, *, completion=None) -> int:
    """Run ``amem exam``; ``completion`` is an injection seam for local tests."""
    parser = build_parser()
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.action == "batch" and args.due_only and args.auto_promote:
        parser.error("--due-only 与 --auto-promote 不能同时使用；复考不会自动晋级")
    if args.action == "list" and args.all and args.status != AWAITING_EXAM:
        parser.error("--all 与显式 --status 不能同时使用")
    as_json = bool(args.json)
    action = args.action
    try:
        legacy = os.getenv("AMEM_LEGACY_EXAM") == "1"
        if not legacy and (
            action == "promote"
            or (action == "batch" and (args.auto_promote or args.due_only))
            or (action == "recheck" and (args.interval_seconds is not None or args.disable_schedule))
        ):
            result = {
                "ok": False, "action": action, "outcome": "legacy_disabled",
                "reason": "此操作仅供显式旧库迁移维护；日常认证不晋级或安排定期复考",
                "promoted": False, "formal_written": False,
            }
            if as_json:
                _json_print(result)
            else:
                print(f"amem exam: {result['reason']}", file=sys.stderr)
            return 1
        repo = resolve_memory_repo(args.memory_repo)
        if action == "list":
            if type(args.limit) is not int or not 0 <= args.limit <= 500:
                raise ValueError("--limit 必须是 0–500 的整数")
            page = list_candidates(
                Path(repo),
                project=args.project,
                status=None if args.all else args.status,
                limit=args.limit,
                include_promoted=bool(args.include_promoted or args.all),
                offset=args.offset, metadata_page=True,
            )
            result = {"ok": True, "action": "list", **page}
        elif action == "run":
            result = {
                **run_exam(repo, args.candidate_id, project=args.project, completion=completion),
                "action": "run",
            }
            result["ok"] = bool(result["passed"])
        elif action == "show":
            result = {**show_candidate(repo, args.candidate_id), "action": "show"}
        elif action == "promote":
            result = {
                **promote_candidate(
                    repo, args.candidate_id, project=args.project, operator=args.operator,
                ),
                "action": "promote",
            }
            result["ok"] = bool(result["promoted"])
        elif action == "recheck" and not legacy:
            # Direct, current-evidence adjudication; never replays a blind exam.
            result = {
                **run_exam(repo, args.candidate_id, project=args.project),
                "action": "recheck",
            }
            result["ok"] = bool(result["passed"])
        elif action == "recheck":
            result = {
                **recheck_candidate(
                    repo,
                    args.candidate_id,
                    project=args.project,
                    completion=completion,
                    operator=args.operator,
                    interval_seconds=args.interval_seconds,
                    disable_schedule=args.disable_schedule,
                ),
                "action": "recheck",
            }
        elif args.due_only:
            result = run_due_rechecks(
                repo,
                enabled=True,
                limit=args.limit,
                project=args.project,
                completion=completion,
                operator=args.operator,
            )
        else:
            result = run_exam_batch(
                repo,
                limit=args.limit,
                project=args.project,
                auto_promote=args.auto_promote,
                operator=args.operator,
                completion=completion,
            )
        succeeded = _success(action if not (action == "batch" and args.due_only) else "recheck_due", result)
        if as_json:
            _json_print(result)
        else:
            _print_result(result.get("action", action), result)
        return 0 if succeeded else 1
    except (ValueError, FileNotFoundError, OSError, RuntimeError, sqlite3.Error) as exc:
        message = " ".join(str(exc).split()) or type(exc).__name__
        if as_json:
            _json_print({
                "ok": False,
                "action": action,
                "outcome": "error",
                "reason": message,
                "error": type(exc).__name__,
            })
        else:
            print(f"amem exam: {message}", file=sys.stderr)
        return 1


cli = main
