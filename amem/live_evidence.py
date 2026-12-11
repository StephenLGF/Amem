"""Read-only evidence from local Git and the configured Gitee CLI."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from amem.redact import redact_text


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, capture_output=True, text=True, check=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"{command[0]} 查询失败（{type(exc).__name__}）") from exc


def _git(repo: str, sha: str, branch: str) -> dict:
    if not re.fullmatch(r"[a-fA-F0-9]{7,64}", sha):
        raise ValueError("commit 须为 7 到 64 位十六进制 SHA")
    if branch and (branch.startswith("-") or not re.fullmatch(r"[\w./-]+", branch)):
        raise ValueError("无效的目标分支")
    worktree = Path(repo).expanduser().resolve(strict=True)
    git = ["git", "-C", str(worktree)]
    full = _run(git + ["rev-parse", "--verify", "--end-of-options", sha + "^{commit}"]).stdout.strip()
    header = _run(git + ["show", "-s", "--format=%H%n%an%n%cI%n%s", full]).stdout.split("\n", 3)
    result = {"sha": header[0], "author": header[1], "date": header[2], "subject": redact_text(header[3].rstrip("\n")),
              "repository": str(worktree)}
    if branch:
        tip = _run(git + ["rev-parse", "--verify", "--end-of-options", branch + "^{commit}"]).stdout.strip()
        process = subprocess.run(git + ["merge-base", "--is-ancestor", full, tip],
                                 capture_output=True, timeout=20)
        if process.returncode not in (0, 1):
            raise ValueError("无法核对目标分支可达性")
        result.update(target_branch=branch, target_tip=tip, reachable=process.returncode == 0,
                      freshness="本地 Git 引用")
    return result


def _gitee(kind: str, value: str, repo: str, profile: str) -> dict:
    if kind == "pr":
        if not re.fullmatch(r"[1-9]\d*", value) or not re.fullmatch(r"[\w./-]+", repo) or repo.startswith("-"):
            raise ValueError("PR 查询须指定正整数编号和 --pr-repo 仓库")
        args = ["code", "pr", "view", value, "--repo", repo, "--json"]
    else:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*-\d+", value):
            raise ValueError("无效的番茄卡片编号")
        args = ["team", "item", "view", value, "--output", "json"]
    if profile:
        if profile.startswith("-") or not re.fullmatch(r"[\w.-]+", profile):
            raise ValueError("无效的 Gitee profile")
        args.extend(["--profile", profile])
    executable = shutil.which("gitee") or str(Path.home() / ".local" / "bin" / "gitee")
    proc = _run([executable, *args])
    data = None
    for stream in (proc.stdout, proc.stderr):
        # Some installed Gitee versions emit Code PR JSON on stderr after a progress marker.
        clean = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", stream).strip()
        if clean.startswith("{"):
            try:
                data = json.loads(clean)
                break
            except json.JSONDecodeError:
                continue
    if not isinstance(data, dict):
        raise ValueError("Gitee 未返回对象格式")
    for key in ("data", "pull_request", "item"):
        if isinstance(data.get(key), dict):
            data = data[key]
    fields = ("id", "number", "iid", "key", "title", "name", "state", "status", "status_name", "merged",
              "merged_at", "merge_commit_sha", "web_url", "html_url", "url", "source_branch", "target_branch", "head", "base")
    selected = {}
    for key in fields:
        value = data.get(key)
        if isinstance(value, (str, int, bool)):
            selected[key] = redact_text(value) if isinstance(value, str) else value
        if isinstance(value, dict):
            selected[key] = {field: redact_text(str(value[field])) for field in ("name", "ref", "key", "sha", "id", "type") if isinstance(value.get(field), (str,int))}
    if not selected:
        raise ValueError("Gitee 未返回可用的状态字段")
    return selected


def collect_live(*, repo: str = "", commit: str = "", branch: str = "", pr: str = "",
                 pr_repo: str = "", card: str = "", profile: str = "") -> list[dict]:
    result = []
    lookups = []
    if commit:
        lookups.append(("git", commit, lambda: _git(repo, commit, branch)))
    if pr:
        lookups.append(("pr", f"{pr_repo}#{pr}", lambda: _gitee("pr", pr, pr_repo, profile)))
    if card:
        lookups.append(("tomato", card, lambda: _gitee("card", card, "", profile)))
    for kind, identifier, lookup in lookups:
        try:
            if kind == "git" and not repo:
                raise ValueError("提交查询须指定 --repo 本地仓库")
            result.append({"kind": kind, "source": identifier, "ok": True, "data": lookup()})
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            result.append({"kind": kind, "source": identifier, "ok": False, "error": redact_text(str(exc))})
    return result
