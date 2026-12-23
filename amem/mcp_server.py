"""Zero-dependency stdio MCP server for the standalone Obsidian shared memory vault."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, TextIO

from amem import __version__
from amem.history import ALL_SOURCES, sync_history
from amem.usage_metrics import (
    ENTRY_MCP_QUERY,
    ENTRY_MCP_SEARCH,
    record as record_usage,
)
from amem.store import (
    daily_note_path,
    log_daily_progress,
    promote_note,
    remember_fact,
    resolve_memory_repo,
    search_memory,
)
from amem.submission import SUBMISSION_SCHEMA, SubmissionError, submit_memory

DEFAULT_PROTOCOL_VERSION = "2024-11-05"
_BUILD_COMMIT = re.compile(r"[0-9a-f]{7,64}\Z", re.IGNORECASE)


def _build_commit() -> str | None:
    """Read a stamped commit or the running source checkout's exact HEAD."""
    stamped = os.environ.get("AMEM_BUILD_COMMIT", "").strip()
    if _BUILD_COMMIT.fullmatch(stamped):
        return stamped.casefold()
    root = Path(__file__).resolve().parent.parent
    try:
        metadata = json.loads((root / ".release-source.json").read_text(encoding="utf-8"))
        commit = metadata.get("commit") if isinstance(metadata, dict) else None
        if isinstance(commit, str) and _BUILD_COMMIT.fullmatch(commit):
            return commit.casefold()
    except (OSError, ValueError):
        pass
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=2, check=False,
            env={key: value for key, value in os.environ.items()
                 if not key.startswith("GIT_")},
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    candidate = completed.stdout.strip()
    if completed.returncode == 0 and _BUILD_COMMIT.fullmatch(candidate):
        return candidate.casefold()
    return None


def build_info() -> dict[str, Any]:
    """Return only non-sensitive facts about the running program."""
    return {
        "name": "amem",
        "version": __version__,
        "build_commit": _build_commit(),
    }


SERVER_INSTRUCTIONS = (
    "Personal external memory (exocortex) in Obsidian (~/agent-memory) shared across Antigravity, Codex, Claude Code, and DSH. "
    "RECOMMENDED AGENT WRITE PATH: call memory_submit with ONE JSON object "
    "{kind:'daily'|'doc'|'learn'|'remember', agent, project, key, title, summary, "
    "evidence:[{type:'commit'|'doc'|'pr'|'session'|'task'|'file', ref}], ...}. "
    "The same object works with CLI `amem submit --file PATH|-`; both share one schema and validate before writing. "
    "Kind requirements: daily also needs status done|doing|blocked; doc needs location/role and a structured body for prd|ref; "
    "learn needs before; remember needs section. Observed daily/doc records can be recorded directly. Inferred work, learn and remember become unexamined candidates. Use claim_kind=inferred to stage a daily/doc inference. "
    "Tracks three pillars: (1) What the user READ (external PRDs/specs -> memory_submit kind='doc' role='prd'|'ref' with structured body in docs/refs/); "
    "(2) What the user DID (code commits/diffstats + authored docs/tables/PRs -> memory_submit kind='daily' & kind='doc' role='output'); "
    "(3) What the user LEARNED (corrections from discussions/reviews -> memory_submit kind='learn' with before/summary; "
    "project feature specs -> memory_submit kind='remember' section='<feature>', evergreen & Git-tracked, never linking to daily/). "
    "memory_query is read-only and starts with deposited evidence. "
    "On a gap it may read scoped code or one requirement/design document preauthorized by the user, without publishing. "
    "use_model=true can synthesize from deposited results; fallback code/doc excerpts are returned separately. "
    "Legacy auto_acquire and PR/card/history lookups are disabled. "
    "Source-owning agents should deposit evidence using amem ingest or amem submit. "
    "For normal questions use memory_query. If official evidence is missing, AMem may return a local prepared-library "
    "reference clearly marked unexamined, without promoting it or sending its contents to the model. "
    "Legacy tools memory_save/daily_log/docs_register remain for compatibility. "
    "Always call docs_search first when asked where a doc/PRD/table/PR is. Never store secrets."
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "amem_info",
        "description": (
            "Return the actual running amem program version and build commit. "
            "Lightweight, local, read-only, and free of paths or environment values."
        ),
        "inputSchema": {
            "type": "object", "properties": {}, "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "memory_submit",
        "description": (
            "RECOMMENDED unified agent write entry. Accepts exactly one JSON object with kind=daily|doc|learn|remember, "
            "agent, project, key, title, summary, and at least one evidence {type,ref}. Shared schema with "
            "`amem submit --file`; validation runs before any write and invalid requests are never partially persisted. "
            "Kind extras: daily status=done|doing|blocked; doc location+role (prd/ref need structured body); learn before; "
            "remember section. Learn/remember and claim_kind=inferred go to prepared candidate storage, never directly to the formal index. "
            "Legacy daily_log/docs_register/memory_save remain for compatibility."
        ),
        "inputSchema": SUBMISSION_SCHEMA,
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "memory_search",
        "description": (
            "Search the shared Obsidian vault across curated memory (MEMORY.md/projects), daily notes, "
            "parent sessions, archived conversation history, and TB task notes without calling an LLM. "
            "Use this first for keywords; for a synthesized answer, use memory_query."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Case-insensitive keywords (space-separated AND)."},
                "scope": {
                    "type": "string",
                    "enum": ["all", "docs", "memory", "daily", "sessions", "history", "tasks"],
                    "default": "all",
                },
                "workspace": {"type": "string", "description": "Optional workspace path or project name filter."},
                "date": {"type": "string", "description": "Exact evidence source date YYYY-MM-DD; only all/memory scopes."},
                "tags": {
                    "type": "array", "items": {"type": "string"}, "default": [],
                    "description": "Optional formal-knowledge tags; every supplied tag must match (AND).",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 15},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "memory_query",
        "description": (
            "Search formal knowledge first. Without tag filters, a miss may return matching prepared evidence locally with "
            "knowledge_tier=prepared and verified=false; this does not promote it or write anything. "
            "With tags, every hit must match all tags and only formal local/validated-ES evidence is returned. "
            "Read-only, deposited evidence first; on a gap optionally read one preauthorized repository's code "
            "or one preauthorized requirement/design document, without writes or ingestion. "
            "Send code/doc material deliberately via an explicit Agent submission if it should be retained. "
            "The configured model composes only from deposited material. Legacy auto_acquire and PR/card/history "
            "lookup parameters cannot enable broad acquisition. "
            "Submit new material using amem ingest or amem submit."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "keywords": {"type": "string"},
                "project": {"type": "string"},
                "tags": {
                    "type": "array", "items": {"type": "string"}, "default": [],
                    "description": "Optional formal-knowledge AND tags shared by every model/local search.",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 8},
                "use_model": {"type": "boolean", "default": False},
                "auto_acquire": {
                    "type": "boolean", "default": False,
                    "description": "Deprecated compatibility parameter. Both values are ignored; no source acquisition or writes.",
                },
                "repo": {"type": "string", "description": "Exact local Git root already approved in AMEM_QUERY_CODE_ROOTS; code-only gap fallback."},
                "document": {"type": "string", "description": "Exact Feishu/Lark requirement/design document URL preapproved in AMEM_QUERY_DOCUMENTS."},
                **{name: {"type": "string", "description": "Deprecated; ignored without performing a live lookup."}
                   for name in ("commit", "branch", "pr", "pr_repo", "card", "profile")}
            },
            "additionalProperties": False
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
    },
    {
        "name": "memory_save",
        "description": (
            "Save a durable long-term decision, preference, or verified finding into ~/agent-memory/projects/<repo>.md "
            "(or a custom topic). Optional long body is saved into sessions/ with Obsidian backlinks."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["title", "summary"],
            "properties": {
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "topic": {"type": "string", "description": "e.g. projects/tb, projects/plugin-test-manager, or 'learnings' for personal corrections/lessons."},
                "section": {"type": "string", "description": "Optional feature module or learning category heading (## <section>)."},
                "before": {"type": "string", "description": "Optional prior assumption that was corrected (formats as '原认知：... → 纠正/结论：...')."},
                "workspace": {"type": "string"},
                "scope": {"type": "string"},
                "agent": {"type": "string", "default": "antigravity"},
                "source": {"type": "string"},
                "body": {"type": "string", "description": "Optional detailed Markdown note stored in sessions/."},
                "key": {"type": "string"},
                "commit": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "daily_log",
        "description": (
            "Record or update today's high-signal work progress/milestone in daily/YYYY-MM-DD.md. "
            "Pass a stable key to update an existing bullet (e.g. doing -> done) without duplicates."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["title"],
            "properties": {
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "project": {"type": "string"},
                "workspace": {"type": "string"},
                "status": {"type": "string", "enum": ["done", "doing", "in_progress", "todo", "blocked"], "default": "done"},
                "agent": {"type": "string", "default": "antigravity"},
                "source": {"type": "string"},
                "key": {"type": "string"},
                "date": {"type": "string", "description": "Optional YYYY-MM-DD (default: today)."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "daily_show",
        "description": "Read a specific day's Obsidian daily progress note (default: today).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Optional YYYY-MM-DD (default: today)."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "memory_promote",
        "description": "Promote a task or history note inside ~/agent-memory into curated long-term memory.",
        "inputSchema": {
            "type": "object",
            "required": ["note_ref"],
            "properties": {
                "note_ref": {"type": "string", "description": "Task ID, history short ID, or relative path (e.g. tasks/tb-... or history/antigravity/...)."},
                "summary": {"type": "string"},
                "topic": {"type": "string"},
                "scope": {"type": "string"},
                "commit": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "history_sync",
        "description": (
            "Incrementally archive local Antigravity/Codex/Claude/Cursor/DSH/OpenClaw/TB histories into ~/agent-memory/history, "
            "extract conversation process & deliverables, and update daily code/commit stats."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sources": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(ALL_SOURCES)},
                },
                "since": {"type": "string", "description": "Optional YYYY-MM-DD lower bound."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "git_report",
        "description": (
            "Collect exact per-repo Git commits (SHA, time, subject, files, +ins/-del) and uncommitted diffstats "
            "for one or more workspaces on a given YYYY-MM-DD date."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["repos"],
            "properties": {
                "repos": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "date": {"type": "string", "description": "Optional YYYY-MM-DD (default: today)."},
                "include_uncommitted": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "docs_register",
        "description": (
            "Register or update a Feishu doc/base/sheet/wiki, local tech doc, PR (role='output'), or an external "
            "requirement doc/PRD/reference spec (role='prd'|'ref') in ~/agent-memory/docs/INDEX.md. "
            "Pass body for PRDs/refs to save a distilled structured summary note under docs/refs/<slug>.md."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["title", "location"],
            "properties": {
                "title": {"type": "string", "description": "Clear document, PRD, or table name."},
                "location": {"type": "string", "description": "Feishu/PR URL or absolute local file path."},
                "kind": {
                    "type": "string",
                    "enum": ["auto", "feishu-doc", "feishu-base", "feishu-sheet", "feishu-wiki", "feishu-minutes", "feishu-slides", "local-doc", "pr", "link"],
                    "default": "auto",
                },
                "role": {
                    "type": "string",
                    "enum": ["output", "prd", "ref"],
                    "default": "output",
                    "description": "output=user/agent authored deliverable; prd=input requirement doc; ref=external reference/spec.",
                },
                "summary": {"type": "string", "description": "One-line description of what this doc covers."},
                "body": {
                    "type": "string",
                    "description": "Optional structured Markdown summary (recommended for PRDs/refs) saved to docs/refs/<slug>.md.",
                },
                "aliases": {"type": "string", "description": "Comma-separated search aliases/keywords."},
                "project": {"type": "string"},
                "workspace": {"type": "string"},
                "source": {"type": "string"},
                "extra_links": {"type": "array", "items": {"type": "string"}},
                "key": {"type": "string", "description": "Optional stable key to update an existing entry & ref note in place."},
                "agent": {"type": "string", "default": "antigravity"},
                "commit": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "docs_search",
        "description": (
            "Instantly search the cross-project horizontal document index (~/agent-memory/docs/INDEX.md) "
            "and structured PRD/ref briefs (docs/refs/) by title, alias, keyword, kind, role, or project."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords or document alias (fuzzy Chinese supported)."},
                "kind": {"type": "string", "default": "all", "description": "all, feishu, feishu-base, feishu-doc, local-doc, pr, ..."},
                "role": {"type": "string", "default": "all", "description": "all, output, input, prd, ref"},
                "project": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
]


def call_tool(name: str, arguments: dict[str, Any] | None, memory_repo: Path) -> tuple[dict[str, Any], bool]:
    args = arguments if isinstance(arguments, dict) else {}
    if name in {"amem_info", "server_info"}:
        return build_info(), False
    if name == "memory_submit":
        try:
            return submit_memory(args, memory_repo=memory_repo), False
        except SubmissionError as exc:
            return exc.payload(), True
        except (ValueError, FileNotFoundError, OSError) as exc:
            return {"error": str(exc)}, True
    if name == "memory_search":
        raw_limit = args.get("limit", 15)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1:
            raise ValueError("limit 必须是正整数")
        from amem.index_service import normalize_tags

        result = search_memory(
            query=str(args.get("query") or ""),
            workspace=str(args.get("workspace") or ""),
            scope=str(args.get("scope") or "all"),
            limit=min(raw_limit, 50),
            memory_repo=memory_repo,
            tags=normalize_tags(args.get("tags", ())),
            ranked=True,
            source_day=args.get("date", ""),
        )
        entries = result.get("entries")
        record_usage(
            memory_repo, entrypoint=ENTRY_MCP_SEARCH,
            hits=result.get("count", len(entries) if isinstance(entries, list) else 0),
        )
        return result, False
    if name == "memory_query":
        from amem.index_service import normalize_tags
        from amem.knowledge import answer

        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query 不能为空")
        limit = args.get("limit", 8)
        if type(limit) is not int or not 1 <= limit <= 30:
            raise ValueError("limit 取值 1–30")
        use_model = args.get("use_model", False) is True
        result = answer(
            query, repo=memory_repo, keywords=str(args.get("keywords") or ""),
            project=str(args.get("project") or ""), limit=limit,
            use_model=use_model, prefer_local_daily=True, auto_acquire=False,
            code_repo=str(args.get("repo") or ""), document=str(args.get("document") or ""),
            tags=normalize_tags(args.get("tags", ())),
        )
        evidence = result.get("evidence")
        record_usage(
            memory_repo, entrypoint=ENTRY_MCP_QUERY,
            hits=len(evidence) if isinstance(evidence, list) else 0,
        )
        return result, False
    if name == "memory_save":
        from amem.candidate_stage import stage_legacy_note
        return stage_legacy_note(
            kind="remember", title=str(args.get("title") or ""), summary=str(args.get("summary") or ""),
            topic=args.get("topic"),
            section=args.get("section"),
            before=args.get("before"),
            workspace=args.get("workspace"),
            scope=args.get("scope"),
            agent=str(args.get("agent") or "antigravity"),
            source=args.get("source"),
            body=args.get("body"),
            key=args.get("key"),
            memory_repo=memory_repo,
            commit=bool(args.get("commit", False)),
        ), False
    if name == "daily_log":
        return log_daily_progress(
            str(args.get("title") or ""),
            summary=args.get("summary"),
            project=args.get("project"),
            workspace=args.get("workspace"),
            status=str(args.get("status") or "done"),
            agent=str(args.get("agent") or "antigravity"),
            source=args.get("source"),
            key=args.get("key"),
            date=args.get("date"),
            memory_repo=memory_repo,
        ), False
    if name == "daily_show":
        path = daily_note_path(args.get("date"), memory_repo=memory_repo)
        exists = path.is_file()
        return {
            "path": str(path),
            "exists": exists,
            "content": path.read_text(encoding="utf-8") if exists else "",
        }, False
    if name == "memory_promote":
        from amem.candidate_stage import stage_promotion
        return stage_promotion(
            str(args.get("note_ref") or ""),
            summary=args.get("summary"),
            topic=args.get("topic"),
            scope=args.get("scope"),
            memory_repo=memory_repo,
            commit=bool(args.get("commit", False)),
        ), False
    if name == "history_sync":
        sources = args.get("sources") or list(ALL_SOURCES)
        return sync_history(sources=sources, since=args.get("since"), memory_repo=memory_repo), False
    if name == "git_report":
        from amem.git_stats import collect_git_report
        from amem.store import _today_str

        repos = args.get("repos")
        if not isinstance(repos, list) or not repos:
            raise ValueError("repos 必须是非空路径数组")
        day = _today_str(args.get("date"))
        inc = args.get("include_uncommitted")
        return {
            "date": day,
            "repos": collect_git_report(repos, day, include_uncommitted=bool(inc) if inc is not None else None),
        }, False
    if name == "docs_register":
        from amem.docs_index import register_doc

        return register_doc(
            str(args.get("title") or ""),
            str(args.get("location") or ""),
            kind=str(args.get("kind") or "auto"),
            role=str(args.get("role") or "output"),
            summary=str(args.get("summary") or ""),
            body=args.get("body"),
            aliases=args.get("aliases"),
            project=args.get("project"),
            workspace=args.get("workspace"),
            source=args.get("source"),
            extra_links=args.get("extra_links"),
            key=args.get("key"),
            agent=str(args.get("agent") or "antigravity"),
            memory_repo=memory_repo,
            commit=bool(args.get("commit", False)),
        ), False
    if name == "docs_search":
        from amem.docs_index import search_docs

        raw_limit = args.get("limit", 20)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1:
            raise ValueError("limit 必须是正整数")
        return search_docs(
            query=str(args.get("query") or ""),
            kind=str(args.get("kind") or "all"),
            role=str(args.get("role") or "all"),
            project=str(args.get("project") or ""),
            limit=min(raw_limit, 100),
            memory_repo=memory_repo,
        ), False
    raise KeyError(f"unknown tool: {name}")


def handle_message(message: dict[str, Any], memory_repo: Path) -> dict[str, Any] | None:
    msg_id = message.get("id")
    is_notification = "id" not in message
    method = message.get("method")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    if not isinstance(method, str):
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32600, "message": "Invalid Request"}}
    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        req = params.get("protocolVersion")
        protocol = req if isinstance(req, str) and req.strip() else DEFAULT_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": protocol,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "amem", "version": __version__,
                               "buildCommit": _build_commit()},
                "instructions": SERVER_INSTRUCTIONS,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "tools": [
                tool for tool in TOOLS
                if tool["name"] not in {"history_sync", "amem_info"}
            ],
        }}
    if method == "tools/call":
        tool_name = params.get("name")
        tool_args = params.get("arguments")
        if not isinstance(tool_name, str) or not tool_name:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "missing tool name"}}
        try:
            payload, is_error = call_tool(tool_name, tool_args, memory_repo)
        except KeyError as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": str(exc)}}
        except (ValueError, FileNotFoundError, OSError, json.JSONDecodeError) as exc:
            payload, is_error = {"error": str(exc)}, True
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                "isError": is_error,
            },
        }
    if is_notification:
        return None
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def serve_stdio(
    memory_repo: Path,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            response: dict[str, Any] | None = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
        else:
            response = (
                handle_message(message, memory_repo)
                if isinstance(message, dict)
                else {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "expected object"}}
            )
        if response is not None:
            out_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
            out_stream.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="amem mcp", description="Run the standalone Obsidian memory MCP server")
    parser.add_argument("--memory-repo", help="Agent Memory Repo directory (default: AMEM_REPO or ~/agent-memory)")
    args = parser.parse_args(argv)
    repo = resolve_memory_repo(args.memory_repo)
    try:
        return serve_stdio(repo)
    except KeyboardInterrupt:
        return 0
