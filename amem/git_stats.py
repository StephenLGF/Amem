"""Collect exact per-repo Git commits and uncommitted diffstats for Obsidian daily notes."""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from amem.store import project_slug


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=15,
    )


def _git_root(path: Path) -> Path | None:
    if not path.is_dir():
        return None
    try:
        res = _git(path, "rev-parse", "--show-toplevel")
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    return Path(res.stdout.strip()).resolve()


def _parse_numstat(text: str) -> tuple[int, int, list[str]]:
    added = 0
    deleted = 0
    files: list[str] = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        ins_raw, del_raw, fpath = parts[0], parts[1], parts[2].strip()
        if ins_raw.isdigit():
            added += int(ins_raw)
        if del_raw.isdigit():
            deleted += int(del_raw)
        if fpath and fpath not in files:
            files.append(fpath)
    return added, deleted, files


def _count_untracked_lines(repo: Path, rel_paths: list[str]) -> int:
    total = 0
    for rel in rel_paths:
        p = repo / rel
        if not p.is_file():
            continue
        try:
            if p.stat().st_size > 2_000_000:
                continue
            data = p.read_bytes()
            if b"\x00" in data[:1024]:
                continue
            total += data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        except OSError:
            continue
    return total


def collect_repo_day_stats(
    workspace: Path | str,
    day: str,
    *,
    include_uncommitted: bool = False,
) -> dict[str, Any] | None:
    root = _git_root(Path(workspace).expanduser())
    if root is None:
        return None

    branch_res = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_res.stdout.strip() if branch_res.returncode == 0 else ""

    # Commits across all branches on this exact local calendar day (including worktree/PR branches).
    sep = "\x1e"
    fmt = f"{sep}%H\t%cd\t%an\t%s"
    log_res = _git(
        root,
        "log",
        "--all",
        f"--since-as-filter={day} 00:00:00",
        f"--before={day} 23:59:59",
        "--date=format-local:%H:%M",
        "--diff-merges=first-parent",
        f"--pretty=format:{fmt}",
        "--numstat",
    )
    commits: list[dict[str, Any]] = []
    commit_files_union: set[str] = set()
    commit_added = 0
    commit_deleted = 0

    if log_res.returncode == 0 and log_res.stdout.strip():
        seen_shas: set[str] = set()
        for chunk in log_res.stdout.split(sep):
            chunk = chunk.strip()
            if not chunk:
                continue
            lines = chunk.splitlines()
            header = lines[0].split("\t", 3)
            if len(header) < 4:
                continue
            sha, hm, author, subject = (field.strip() for field in header)
            if sha in seen_shas:
                continue
            seen_shas.add(sha)
            ins, dels, files = _parse_numstat("\n".join(lines[1:]))
            commit_added += ins
            commit_deleted += dels
            commit_files_union.update(files)
            commits.append({
                "sha": sha,
                "time": hm,
                "subject": subject,
                "author": author,
                "files_count": len(files),
                "added": ins,
                "deleted": dels,
                "files": files,
            })

    uncommitted: dict[str, Any] | None = None
    if include_uncommitted:
        st_res = _git(root, "status", "--porcelain")
        if st_res.returncode == 0 and st_res.stdout.strip():
            net_diff = _git(root, "diff", "HEAD", "--numstat")
            if net_diff.returncode != 0:
                net_diff = _git(root, "diff", "--cached", "--numstat")
            net_ins, net_del, tracked_files = _parse_numstat(net_diff.stdout)
            untracked = [
                name for name in _git(root, "ls-files", "--others", "--exclude-standard", "-z").stdout.split("\0")
                if name
            ]
            untracked_ins = _count_untracked_lines(root, untracked)
            all_dirty = list(dict.fromkeys(tracked_files + untracked))
            if all_dirty:
                uncommitted = {
                    "files_count": len(all_dirty),
                    "added": net_ins + untracked_ins,
                    "deleted": net_del,
                    "untracked_count": len(untracked),
                    "files": all_dirty,
                }

    if not commits and not uncommitted:
        return None

    return {
        "project": project_slug(root) or root.name,
        "repo": str(root),
        "branch": branch,
        "day": day,
        "commit_count": len(commits),
        "commit_files_count": len(commit_files_union),
        "commit_added": commit_added,
        "commit_deleted": commit_deleted,
        "commits": commits,
        "uncommitted": uncommitted,
    }


def collect_git_report(
    workspaces: Iterable[Path | str],
    day: str,
    *,
    include_uncommitted: bool | None = None,
) -> list[dict[str, Any]]:
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    want_dirty = (day == today) if include_uncommitted is None else include_uncommitted
    seen_roots: set[Path] = set()
    reports: list[dict[str, Any]] = []
    for raw in workspaces:
        if not raw:
            continue
        root = _git_root(Path(raw).expanduser())
        if root is None or root in seen_roots:
            continue
        seen_roots.add(root)
        stat = collect_repo_day_stats(root, day, include_uncommitted=want_dirty)
        if stat is not None:
            reports.append(stat)
    reports.sort(key=lambda r: r["project"])
    return reports


def render_git_section(reports: list[dict[str, Any]]) -> str:
    """Render per-project commit + uncommitted diffstat Markdown lines for daily notes."""
    if not reports:
        return ""
    blocks: list[str] = [
        "范围为本机已有 Git 引用可达的提交，包含其他分支和作者。行数按逐提交累计；合并提交对比第一父提交。"
        "未提交改动为采集时工作区快照。"
    ]
    for item in reports:
        proj = item["project"]
        branch = f" (`{item['branch']}`)" if item.get("branch") else ""
        parts: list[str] = []
        if item["commit_count"]:
            parts.append(
                f"{item['commit_count']} commits / {item['commit_files_count']} 文件 / "
                f"+{item['commit_added']} -{item['commit_deleted']}"
            )
        else:
            parts.append("0 commits")
        unc = item.get("uncommitted")
        if isinstance(unc, dict):
            parts.append(
                f"未提交 {unc['files_count']} 文件（+{unc['added']} -{unc['deleted']}）"
            )
        lines = [f"- **[[projects/{proj}]]**{branch}：{'；'.join(parts)}"]
        for c in item.get("commits") or []:
            file_hint = " · " + ", ".join(f"`{name}`" for name in c["files"]) if c["files"] else ""
            lines.append(
                f"  - commit `{c['sha']}` `{c['time']}` {c['subject']} · {c['author']} — "
                f"{c['files_count']} 文件 `+{c['added']} -{c['deleted']}`{file_hint}"
            )
        if isinstance(unc, dict):
            file_list = ", ".join(f"`{f}`" for f in unc["files"])
            lines.append(
                f"  - 未提交改动：{unc['files_count']} 文件 `+{unc['added']} -{unc['deleted']}`：{file_list}"
            )
        blocks.append("\n".join(lines))
    return "\n".join(blocks)
