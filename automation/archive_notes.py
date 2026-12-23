#!/usr/bin/env python3
"""Safely preview or commit only AMem daily/extracted Markdown notes.

The command is deliberately dry-run by default.  With ``--apply`` it builds a
throwaway Git index so existing staged and unstaged work is never staged into
this archive commit.  Git hooks are executed normally and nothing is pushed.
"""

from __future__ import annotations

import argparse
import datetime as _date
import os
import re
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Sequence

_COMMIT_MESSAGE = "chore: archive daily notes"
_DAILY_NAME = re.compile(r"daily/(\d{4}-\d{2}-\d{2})\.md\Z")
_EXTRACTED_NAME = re.compile(
    r"knowledge/extracted/(?:[0-9a-f]{16}|[0-9a-f]{64})\.md\Z"
)

# These are intentionally conservative: a false positive skips one note, while
# a false negative can publish a secret to durable history.
_CREDENTIAL_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"(?i)(?<![a-z0-9])(?:api[_-]?key|access[_-]?key|auth(?:orization)?[_-]?token|"
        r"client[_-]?secret|credentials?|passwd|password|private[_-]?key|"
        r"secret(?:[_-]?key)?|token|密码|口令|密钥|令牌)\b\s*[\"']?\s*(?:=|:|：|=>)\s*\S"
    ),
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^@\s/]+@"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)\bbearer\s+[a-z0-9._~+/=-]{12,}"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
)

_GIT_REDIRECT_ENV = {
    "GIT_COMMON_DIR",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
}


class ArchiveError(RuntimeError):
    """A safe-to-report archive failure."""


@dataclass(frozen=True)
class StatusEntry:
    path: str
    status: str

    @property
    def has_staged_change(self) -> bool:
        index_status = self.status[0]
        return index_status not in {" ", "?", "!"}


@dataclass
class ArchivePlan:
    repo: Path
    selected: list[str] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)

    @property
    def includes_managed_files(self) -> bool:
        return any(path.startswith("daily/") for path in self.selected)


@dataclass(frozen=True)
class ArchiveResult:
    plan: ArchivePlan
    commit: str | None = None
    committed_paths: tuple[str, ...] = ()


def _git_environment(index: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        if key in _GIT_REDIRECT_ENV or key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            env.pop(key, None)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return env


def _short(raw: bytes, limit: int = 1200) -> str:
    text = raw.decode("utf-8", "replace").strip()
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _git(
    repo: Path,
    args: Sequence[str],
    *,
    index: Path | None = None,
    allow_failure: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    command = ["git", "-C", str(repo), *args]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            check=False,
            env=_git_environment(index),
        )
    except OSError as exc:
        raise ArchiveError(f"cannot execute git: {exc}") from exc
    if result.returncode != 0 and not allow_failure:
        detail = _short(result.stderr) or _short(result.stdout) or f"exit {result.returncode}"
        raise ArchiveError(f"git {' '.join(args[:2])} failed: {detail}")
    return result


def _repo_root(path: Path) -> Path:
    candidate = path.expanduser()
    if not candidate.exists():
        raise ArchiveError(f"repository does not exist: {candidate}")
    if not candidate.is_dir():
        raise ArchiveError(f"repository is not a directory: {candidate}")
    candidate = candidate.resolve()
    shown = _git(candidate, ["rev-parse", "--show-toplevel"])
    root = Path(os.fsdecode(shown.stdout.strip())).resolve()
    inside = _git(root, ["rev-parse", "--is-inside-work-tree"]).stdout.strip()
    if inside != b"true":
        raise ArchiveError(f"not a Git work tree: {candidate}")
    return root


def _parse_status(raw: bytes) -> list[StatusEntry]:
    entries: list[StatusEntry] = []
    fields = raw.split(b"\0")
    index = 0
    while index < len(fields):
        field_value = fields[index]
        index += 1
        if not field_value:
            continue
        if len(field_value) < 4:
            raise ArchiveError("unexpected git status output")
        try:
            status = field_value[:2].decode("ascii")
        except UnicodeDecodeError as exc:
            raise ArchiveError("unexpected git status flags") from exc
        path = os.fsdecode(field_value[3:])
        entries.append(StatusEntry(path, status))
        if status[0] in {"R", "C"}:
            if index >= len(fields) or not fields[index]:
                raise ArchiveError("incomplete renamed status entry")
            source = os.fsdecode(fields[index])
            index += 1
            # The source of a staged rename/copy is also protected staged work.
            entries.append(StatusEntry(source, status[0] + " "))
    return entries


def _allowed_archive_path(path: str) -> bool:
    if PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts:
        return False
    daily = _DAILY_NAME.fullmatch(path)
    if daily:
        try:
            _date.date.fromisoformat(daily.group(1))
        except ValueError:
            return False
        return True
    return _EXTRACTED_NAME.fullmatch(path) is not None


def _linked_component(repo: Path, relative: str) -> bool:
    probe = repo
    for part in PurePosixPath(relative).parts:
        probe /= part
        try:
            if stat.S_ISLNK(os.lstat(probe).st_mode):
                return True
        except FileNotFoundError:
            return False
    return False


def _contains_suspected_credential(text: str) -> bool:
    return any(pattern.search(text) for pattern in _CREDENTIAL_PATTERNS)


def _working_tree_block(repo: Path, relative: str) -> str | None:
    target = repo / relative
    if _linked_component(repo, relative):
        return "link"
    try:
        mode = os.lstat(target).st_mode
    except FileNotFoundError:
        return "deleted"
    except OSError as exc:
        return f"unreadable ({exc.strerror or exc})"
    if not stat.S_ISREG(mode):
        return "not a regular file"
    try:
        data = target.read_bytes()
    except OSError as exc:
        return f"unreadable ({exc.strerror or exc})"
    if b"\0" in data:
        return "binary content"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "not UTF-8 Markdown"
    if _contains_suspected_credential(text):
        return "suspected credential"
    return None


def build_plan(repo: Path) -> ArchivePlan:
    raw_status = _git(
        repo,
        ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=no"],
    ).stdout
    plan = ArchivePlan(repo)
    for entry in _parse_status(raw_status):
        if not _allowed_archive_path(entry.path):
            continue
        if entry.has_staged_change:
            plan.skipped[entry.path] = "already staged"
            continue
        if entry.status[1] == "D":
            plan.skipped[entry.path] = "deleted"
            continue
        blocked = _working_tree_block(repo, entry.path)
        if blocked:
            plan.skipped[entry.path] = blocked
        else:
            plan.selected.append(entry.path)
    plan.selected.sort()
    plan.skipped = dict(sorted(plan.skipped.items()))
    return plan


def _lock_check(repo: Path) -> None:
    binary = Path.home() / ".local" / "bin" / "amem"
    if not binary.is_file():
        raise ArchiveError(f"managed notes require {binary}, but it does not exist")
    try:
        result = subprocess.run(
            [str(binary), "lock", "check", "--memory-repo", str(repo)],
            capture_output=True,
            check=False,
            text=True,
        )
    except OSError as exc:
        raise ArchiveError(f"cannot run managed-note lock check: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        if len(detail) > 1200:
            detail = detail[:1200] + "…"
        raise ArchiveError(
            f"amem lock check failed with exit {result.returncode}"
            + (f": {detail}" if detail else "")
        )


def _head_commit(repo: Path) -> str | None:
    result = _git(repo, ["rev-parse", "--verify", "HEAD^{commit}"], allow_failure=True)
    if result.returncode != 0:
        return None
    return result.stdout.decode("ascii", "replace").strip()


def _prepare_index(repo: Path, selected: Sequence[str], directory: Path) -> Path:
    index = directory / "index"
    if _head_commit(repo) is None:
        _git(repo, ["read-tree", "--empty"], index=index)
    else:
        _git(repo, ["read-tree", "HEAD"], index=index)

    # Re-check immediately before staging so a deleted/link/secret file cannot
    # enter through a race after the dry-run planning pass.
    for relative in selected:
        blocked = _working_tree_block(repo, relative)
        if blocked:
            raise ArchiveError(f"refusing to stage {relative}: {blocked}")
    _git(repo, ["add", "--ignore-removal", "--", *selected], index=index)

    raw_changes = _git(
        repo,
        ["diff", "--cached", "--name-status", "--no-renames", "-z"],
        index=index,
    ).stdout
    changed: list[str] = []
    fields = [field for field in raw_changes.split(b"\0") if field]
    if len(fields) % 2:
        raise ArchiveError("unexpected temporary index change output")
    for position in range(0, len(fields), 2):
        status = fields[position].decode("ascii", "replace")
        path = os.fsdecode(fields[position + 1])
        if status.startswith(("D", "R", "C")) or path not in selected:
            raise ArchiveError(f"temporary index contains unsafe change: {status} {path}")
        changed.append(path)
    if sorted(changed) != list(selected):
        raise ArchiveError("selected files changed while preparing the archive commit")

    raw_stage = _git(repo, ["ls-files", "--stage", "-z", "--", *selected], index=index).stdout
    staged_modes: dict[str, str] = {}
    for item in [field for field in raw_stage.split(b"\0") if field]:
        try:
            metadata, path_raw = item.split(b"\t", 1)
            mode = metadata.split(b" ", 1)[0].decode("ascii")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ArchiveError("unexpected temporary index stage output") from exc
        staged_modes[os.fsdecode(path_raw)] = mode
    if set(staged_modes) != set(selected):
        raise ArchiveError("temporary index did not retain exactly the selected files")
    for relative, mode in staged_modes.items():
        if not mode.startswith("100"):
            raise ArchiveError(f"refusing non-regular staged file {relative} (mode {mode})")
        blob = _git(repo, ["show", ":" + relative], index=index).stdout
        if b"\0" in blob or _contains_suspected_credential(blob.decode("utf-8", "replace")):
            raise ArchiveError(f"unsafe staged content in {relative}")
    return index


def _commit(repo: Path, selected: Sequence[str]) -> str:
    git_dir = Path(os.fsdecode(_git(repo, ["rev-parse", "--absolute-git-dir"]).stdout.strip()))
    if any((git_dir / marker).exists() for marker in (
            "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "index.lock")):
        raise ArchiveError("another Git operation is in progress")
    original_head = _head_commit(repo)
    with tempfile.TemporaryDirectory(prefix="amem-archive-index-") as temp:
        index = _prepare_index(repo, selected, Path(temp))
        if _head_commit(repo) != original_head or _git(
                repo, ["diff", "--cached", "--name-only", "--", *selected]).stdout:
            raise ArchiveError("HEAD or staged notes changed during archive")
        _git(repo, ["commit", "-m", _COMMIT_MESSAGE], index=index)
    result = _git(repo, ["rev-parse", "HEAD"])
    commit = result.stdout.decode("ascii", "replace").strip()
    # Move only the archived paths in the user's real index to the new HEAD.
    # Other staged and unstaged paths are outside this pathspec and remain as-is.
    refresh = _git(repo, ["reset", "-q", "HEAD", "--", *selected], allow_failure=True)
    if refresh.returncode != 0:
        detail = _short(refresh.stderr) or _short(refresh.stdout)
        raise ArchiveError(f"commit {commit} was created, but refreshing its index entries failed: {detail}")
    return commit


def archive(repo_path: Path, *, apply: bool = False) -> ArchiveResult:
    repo = _repo_root(repo_path)
    lock_repo = repo_path.expanduser()
    if not lock_repo.is_absolute():
        lock_repo = Path.cwd() / lock_repo
    plan = build_plan(repo)
    if not apply or not plan.selected:
        return ArchiveResult(plan)
    if plan.includes_managed_files:
        _lock_check(lock_repo)
    commit = _commit(repo, plan.selected)
    return ArchiveResult(plan, commit, tuple(plan.selected))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Preview or commit only daily/YYYY-MM-DD.md and knowledge/extracted/<hash>.md changes.",
    )
    parser.add_argument("--repo", required=True, type=Path, help="memory repository to inspect")
    parser.add_argument("--apply", action="store_true", help="create the archive commit (default: preview only)")
    return parser


def _print_result(result: ArchiveResult, *, apply: bool) -> None:
    if apply:
        for path in result.committed_paths:
            print(f"COMMIT {path}")
    else:
        for path in result.plan.selected:
            print(f"PREVIEW {path}")
    for path, reason in result.plan.skipped.items():
        print(f"SKIP {path}: {reason}")
    if not result.plan.selected:
        print("No eligible archive notes.")
    elif not apply:
        print("Preview only; rerun with --apply to create a commit.")
    if result.commit:
        print(f"Committed {result.commit} ({len(result.committed_paths)} file(s)); not pushed.")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = archive(args.repo, apply=args.apply)
    except ArchiveError as exc:
        print(f"archive-notes: error: {exc}", file=sys.stderr)
        return 1
    _print_result(result, apply=args.apply)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
