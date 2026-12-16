"""受管记忆文件的写入锁：只有 amem 能改，手改在提交时被 pre-commit 拒绝。

三层保证：
1. 清单层：``.amem/lock.json`` 记录每个受管文件由 amem 写完后的 sha256 基线；
2. 提交层：``.git/hooks/pre-commit`` 校验暂存内容与基线一致，否则拒绝提交；
3. 权限层：受管文件常态 0444，只有 amem 写入时才由它自己更新与回设。

受管范围只覆盖 amem 实际维护的知识文件（daily / projects / docs / MEMORY / learnings），
不锁 AGENTS.md（人工规则）、history / tasks / inbox / knowledge（机器归档）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from amem.file_lock import FileLock

LOCK_REL = ".amem/lock.json"
HOOK_MARKER = "# amem write-lock pre-commit guard"
READONLY_MODE = 0o444
WRITABLE_MODE = 0o644
CN_TZ = timezone(timedelta(hours=8))

MANAGED_ROOT_FILES = ("MEMORY.md", "learnings.md", "docs/INDEX.md")
MANAGED_DIR_PREFIXES = ("daily/", "projects/", "docs/refs/")


def _now() -> str:
    return datetime.now(CN_TZ).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 路径与受管判定
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def is_managed_rel(rel: str) -> bool:
    """判断仓库相对路径是否属于受管记忆文件。"""
    if not rel.endswith(".md"):
        return False
    if rel in MANAGED_ROOT_FILES:
        return True
    if any(rel.startswith(prefix) for prefix in MANAGED_DIR_PREFIXES):
        parts = rel.split("/")
        # daily/*.md 只允许一层，避免把归档目录也当作日报
        if parts[0] == "daily":
            return len(parts) == 2
        return True
    return False


def relative_path(repo: Path, path: Path | str) -> str | None:
    try:
        rel = Path(path).expanduser().resolve().relative_to(repo.resolve())
    except (OSError, ValueError):
        return None
    return rel.as_posix()


def managed_paths(repo: Path) -> list[str]:
    """扫描当前工作区里所有受管文件（相对路径，按字典序）。"""
    found: list[str] = []
    for candidate in repo.glob("**/*.md"):
        if ".git" in candidate.parts:
            continue
        rel = relative_path(repo, candidate)
        if rel and is_managed_rel(rel):
            found.append(rel)
    return sorted(found)


# ---------------------------------------------------------------------------
# 基线读写
# ---------------------------------------------------------------------------


def lock_path(repo: Path) -> Path:
    return repo / LOCK_REL


def load_lock(repo: Path) -> dict | None:
    path = lock_path(repo)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{LOCK_REL} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{LOCK_REL} 结构非法：顶层必须是对象")
    data.setdefault("files", {})
    return data


def save_lock(repo: Path, data: dict) -> None:
    path = lock_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.chmod(WRITABLE_MODE)
    tmp.replace(path)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _entry_for(path: Path, via: str) -> dict:
    return {
        "sha256": _sha256_file(path),
        "size": path.stat().st_size,
        "at": _now(),
        "via": via,
    }


# ---------------------------------------------------------------------------
# 权限层
# ---------------------------------------------------------------------------


def _chmod(path: Path, mode: int) -> None:
    try:
        path.chmod(mode)
    except OSError:
        pass


def make_readonly(path: Path) -> None:
    _chmod(path, READONLY_MODE)


def make_writable(path: Path) -> None:
    _chmod(path, WRITABLE_MODE)


# ---------------------------------------------------------------------------
# 写入侧：amem 自己的写路径调用这里
# ---------------------------------------------------------------------------


def repo_root_for_path(path: Path | str) -> Path | None:
    """向上查找带 .amem/lock.json 的仓库根；未上锁的路径返回 None。"""
    try:
        start = Path(path).expanduser().resolve()
    except OSError:
        return None
    for parent in (start if start.is_dir() else start.parent, *start.parents):
        if (parent / LOCK_REL).exists():
            return parent
    return None


def record_write_for_path(path: Path | str, via: str = "amem") -> None:
    """给底层写入函数用：按路径自动找到锁定仓库并登记。"""
    root = repo_root_for_path(path)
    if root is None:
        return
    rel = relative_path(root, path)
    if rel is None or not is_managed_rel(rel):
        return
    record_write(root, [path], via=via)


def _repo_write_lock(repo: Path) -> FileLock:
    """跨进程串行化基线写入（autosync / hook / 手工命令可能并发）。"""
    return FileLock(repo / ".amem" / "lock.lock")


def record_write(repo: Path | str, paths: list[Path | str], via: str = "amem") -> None:
    """amem 写完受管文件后登记基线并回设只读；未上锁仓库直接跳过。

    锁本身出错绝不能吞掉业务写入，但必须显式告警，避免"静默失锁"。
    """
    target_repo = Path(repo).expanduser().resolve()
    with _repo_write_lock(target_repo):
        _record_write_locked(target_repo, paths, via)


def _record_write_locked(repo: Path, paths: list[Path | str], via: str) -> None:
    """持有仓库锁内的实际登记逻辑。"""
    try:
        data = load_lock(repo)
    except ValueError as exc:
        print(f"amem(lock): 基线损坏，跳过登记：{exc}", file=sys.stderr)
        return
    if data is None:
        return
    files: dict = data.setdefault("files", {})
    changed = False
    for raw in paths:
        rel = relative_path(repo, raw)
        if rel is None or not is_managed_rel(rel):
            continue
        target = repo / rel
        if not target.exists():
            continue
        try:
            files[rel] = _entry_for(target, via)
        except OSError as exc:
            print(f"amem(lock): 无法登记 {rel}：{exc}", file=sys.stderr)
            continue
        make_readonly(target)
        changed = True
    if not changed:
        return
    data["updated_at"] = _now()
    try:
        save_lock(repo, data)
    except OSError as exc:
        print(f"amem(lock): 无法更新 {LOCK_REL}：{exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------


def check(repo: Path | str | None = None) -> dict:
    """比对磁盘与基线，返回漂移明细。未上锁时返回 locked=False。"""
    repo = Path(resolve_repo(repo)).expanduser().resolve()
    data = load_lock(repo)
    if data is None:
        return {"locked": False, "ok": True, "repo": str(repo)}
    files: dict = data.get("files", {})
    modified: list[str] = []
    missing: list[str] = []
    unregistered: list[str] = []
    permission: list[str] = []
    for rel, entry in files.items():
        target = repo / rel
        if not target.exists():
            missing.append(rel)
            continue
        try:
            digest = _sha256_file(target)
        except OSError as exc:
            modified.append(f"{rel}（无法读取：{exc}）")
            continue
        if digest != entry.get("sha256"):
            modified.append(rel)
            continue
        if not (target.stat().st_mode & stat.S_IWUSR) == 0:
            permission.append(rel)
    for rel in managed_paths(repo):
        if rel not in files:
            unregistered.append(rel)
    return {
        "locked": True,
        "ok": not (modified or missing or unregistered),
        "repo": str(repo),
        "managed": len(files),
        "modified": modified,
        "missing": missing,
        "unregistered": unregistered,
        "permission": permission,
        "locked_at": data.get("locked_at"),
        "updated_at": data.get("updated_at"),
    }


def staged_violations(repo: Path) -> tuple[list[str], str]:
    """校验暂存区中的受管文件是否由 amem 写入。返回（违规说明, 空）或（[], "")。"""
    data = load_lock(repo)
    if data is None:
        return [], ""
    files: dict = data.get("files", {})
    diff = _git(repo, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")
    if diff.returncode != 0:
        return [], f"无法读取暂存区：{diff.stderr.strip()}"
    names = [item for item in diff.stdout.split("\0") if item]
    problems: list[str] = []
    for rel in names:
        if not is_managed_rel(rel):
            continue
        entry = files.get(rel)
        blob = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-p", f":{rel}"],
            capture_output=True,
            check=False,
        )
        if blob.returncode != 0:
            problems.append(f"{rel}：暂存区内容不可读")
            continue
        # Hash the exact blob bytes. Text-mode universal newlines would turn a
        # staged CRLF file into LF on Windows and falsely reject a valid write.
        digest = _sha256_bytes(blob.stdout)
        if entry is None:
            problems.append(f"{rel}：未经 amem 登记（新文件必须通过 amem submit / lock adopt 写入）")
        elif digest != entry.get("sha256"):
            problems.append(f"{rel}：内容与 amem 基线不一致（手改绕过 CLI）")
    return problems, ""


# ---------------------------------------------------------------------------
# 安装 / 放行 / 解锁
# ---------------------------------------------------------------------------


HOOK_SCRIPT = f"""#!/bin/sh
{HOOK_MARKER}
# 受管记忆文件（daily / projects / docs / MEMORY / learnings）只能由 amem 写入。
# 手改后提交会被拒绝；确需人工放行时执行：amem lock allow <path>
AMEM_BIN="${{AMEM_BIN:-$HOME/.agents/memory-cli/bin/amem}}"
if [ ! -x "$AMEM_BIN" ]; then
  AMEM_BIN="$(command -v amem 2>/dev/null || true)"
fi
if [ -z "$AMEM_BIN" ] || [ ! -x "$AMEM_BIN" ]; then
  echo "amem: 找不到 amem 命令，无法校验受管记忆文件；请设置 AMEM_BIN 后重试" >&2
  exit 1
fi
# Windows Git Bash 常只有 python（没有 python3），供 bin/amem 启动器使用。
if [ -z "${{PYTHON:-}}" ] && ! command -v python3 >/dev/null 2>&1 && command -v python >/dev/null 2>&1; then
  PYTHON=python
  export PYTHON
fi
REPO="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
# 原生 Windows Python 不认识 Git Bash 的 /c/... 路径。
if command -v cygpath >/dev/null 2>&1; then
  REPO="$(cygpath -w "$REPO")"
fi
exec "$AMEM_BIN" lock verify-staged --memory-repo "$REPO"
"""


def _git_dir(repo: Path) -> Path:
    res = _git(repo, "rev-parse", "--git-dir")
    if res.returncode != 0:
        raise ValueError(f"{repo} 不是 Git 仓库：{res.stderr.strip()}")
    raw = res.stdout.strip()
    path = Path(raw)
    return path if path.is_absolute() else (repo / path)


def hook_path(repo: Path) -> Path:
    return _git_dir(repo) / "hooks" / "pre-commit"


def hook_installed(repo: Path) -> bool:
    path = hook_path(repo)
    if not path.exists():
        return False
    try:
        return HOOK_MARKER in path.read_text(encoding="utf-8")
    except OSError:
        return False


def install_hook(repo: Path) -> bool:
    """安装/覆盖 hook；若已有非 amem 的 pre-commit，先备份为 .amem-backup。"""
    path = hook_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        text = path.read_text(encoding="utf-8", errors="ignore")
        if HOOK_MARKER not in text:
            backup = path.with_name(f"{path.name}.amem-backup-{datetime.now(CN_TZ):%Y%m%d%H%M%S}")
            backup.write_text(text, encoding="utf-8")
            backup.chmod(0o755)
    # Path.write_text uses CRLF on Windows; Git Bash hooks must keep LF endings.
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(HOOK_SCRIPT)
    path.chmod(0o755)
    return True


def remove_hook(repo: Path) -> bool:
    path = hook_path(repo)
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    if HOOK_MARKER not in text:
        raise ValueError(f"{path} 不是 amem 安装的 hook，拒绝删除")
    path.unlink()
    return True


PROGRAM_REPO_MARKERS = (("amem", "__init__.py"), ("amem", "cli.py"), ("bin", "amem"))


def ensure_knowledge_repo(repo: Path) -> None:
    """拒绝把 amem 源码仓库当知识库上锁：锁只作用于个人记忆库。

    判断依据是源码包结构（amem/__init__.py + amem/cli.py + bin/amem 任一组合），
    宁可误拒也不误锁代码仓库。
    """
    hits = sum(1 for parts in PROGRAM_REPO_MARKERS if (repo.joinpath(*parts)).exists())
    if hits >= 2:
        raise ValueError(
            f"拒绝在 amem 源码仓库上启用写入锁：{repo}\n"
            "写入锁只用于知识库（默认 ~/agent-memory），程序代码请正常 git 提交。"
        )


def adopt(repo: Path, via: str = "lock adopt") -> dict:
    """把当前工作区的所有受管文件登记为基线并设只读。"""
    repo = Path(repo).expanduser().resolve()
    ensure_knowledge_repo(repo)
    files: dict = {}
    for rel in managed_paths(repo):
        target = repo / rel
        files[rel] = _entry_for(target, via)
        make_readonly(target)
    data = {
        "version": 1,
        "repo": str(repo),
        "locked_at": _now(),
        "updated_at": _now(),
        "files": files,
    }
    save_lock(repo, data)
    return {"managed": len(files)}


def allow(repo: Path, rel_or_path: str) -> dict:
    repo = Path(repo).expanduser().resolve()
    rel = rel_or_path
    if Path(rel_or_path).is_absolute():
        resolved = relative_path(repo, rel_or_path)
        if resolved is None:
            raise ValueError(f"{rel_or_path} 不在 {repo} 内")
        rel = resolved
    rel = rel.replace(os.sep, "/").lstrip("./")
    if not is_managed_rel(rel):
        raise ValueError(f"{rel} 不是受管记忆文件")
    target = repo / rel
    if not target.exists():
        raise ValueError(f"{rel} 不存在")
    data = load_lock(repo)
    if data is None:
        raise ValueError("仓库尚未上锁，先执行 amem lock install")
    data.setdefault("files", {})[rel] = _entry_for(target, "lock allow")
    data["updated_at"] = _now()
    save_lock(repo, data)
    make_readonly(target)
    return {"path": rel, "sha256": data["files"][rel]["sha256"]}


def unlock(repo: Path, keep: bool = False) -> dict:
    """移除 hook 并恢复受管文件可写；keep=True 时保留基线供复查。"""
    repo = Path(repo).expanduser().resolve()
    removed = remove_hook(repo)
    for rel in managed_paths(repo):
        make_writable(repo / rel)
    if not keep:
        path = lock_path(repo)
        if path.exists():
            path.unlink()
    return {"hook_removed": removed, "baseline_kept": keep}


def verify_staged(repo: Path | str | None = None) -> tuple[bool, str]:
    repo = Path(resolve_repo(repo)).expanduser().resolve()
    if load_lock(repo) is None:
        return True, ""
    problems, error = staged_violations(repo)
    if error:
        return False, error
    if not problems:
        return True, ""
    lines = [
        "amem: 以下受管记忆文件不是通过 amem CLI 写入的，提交已拒绝：",
        *(f"  - {item}" for item in problems),
        "",
        "正确做法：用 amem submit / amem daily log / amem docs add / amem remember / amem learn 写入。",
        "确需人工修改时：修改后执行 `amem lock allow <path>` 登记，再提交。",
    ]
    return False, "\n".join(lines)


def resolve_repo(memory_repo: Path | str | None = None) -> Path:
    raw = str(memory_repo).strip() if memory_repo else os.environ.get("AMEM_REPO", "").strip()
    if not raw:
        raw = os.environ.get("TB_MEMORY_REPO", "").strip()
    if not raw:
        raw = str(Path.home() / "agent-memory")
    return Path(raw).expanduser().resolve()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


USAGE = """amem lock - 受管记忆文件的写入锁

用法：
  amem lock status      [--memory-repo DIR] [--json]   查看是否上锁、受管文件数、漂移与权限异常
  amem lock check       [--memory-repo DIR] [--json]   校验磁盘与基线；有漂移时退出码 1
  amem lock install     [--memory-repo DIR] [--json]   以当前内容建立基线、装 pre-commit hook、设只读
  amem lock adopt       [--memory-repo DIR] [--json]   重新登记全部受管文件为基线（CLI 升级或迁移后）
  amem lock allow PATH  [--memory-repo DIR] [--json]   显式放行一个手改过的受管文件
  amem lock unlock      [--memory-repo DIR] [--json]   移除 hook 并恢复可写（--keep 保留基线）
  amem lock verify-staged [--memory-repo DIR]          供 pre-commit hook 调用，校验暂存区
"""


def _cmd_status(args: argparse.Namespace) -> int:
    report = check(args.memory_repo)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
        return 0
    if not report["locked"]:
        print(f"仓库未上锁：{report['repo']}")
        print("  执行 amem lock install 建立基线、安装 pre-commit 守卫并设只读")
        return 0
    print(f"仓库：{report['repo']}")
    print(f"上锁：是（{report['locked_at']} 建立，{report['updated_at']} 更新）")
    print(f"受管：{report['managed']} 个文件 · 后台 hook：{'已安装' if hook_installed(Path(report['repo'])) else '未安装'}")
    print(f"漂移：修改 {len(report['modified'])} · 缺失 {len(report['missing'])} · 未登记 {len(report['unregistered'])} · 权限异常 {len(report['permission'])}")
    for label, key in (("手改/漂移", "modified"), ("缺失", "missing"), ("未登记", "unregistered"), ("权限可写", "permission")):
        for item in report[key]:
            print(f"  - [{label}] {item}")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    report = check(args.memory_repo)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["ok"] else 1
    if not report["locked"]:
        print(f"{report['repo']} 未上锁（无 {LOCK_REL}）")
        return 0
    if report["ok"] and not report["permission"]:
        print(f"锁校验通过：{report['managed']} 个受管文件与 amem 基线一致")
        return 0
    print("锁校验失败：受管记忆文件被绕过 amem 修改")
    for item in report["modified"]:
        print(f"  - 手改/漂移：{item}")
    for item in report["missing"]:
        print(f"  - 缺失：{item}")
    for item in report["unregistered"]:
        print(f"  - 未登记（新文件需 amem 写入或 lock adopt）：{item}")
    for item in report["permission"]:
        print(f"  - 权限可写（应 0444）：{item}")
    print("修复：amem lock adopt（认可以当前内容为准）或 amem lock allow <path>（逐个放行）")
    return 1


def _cmd_install(args: argparse.Namespace) -> int:
    repo = Path(resolve_repo(args.memory_repo)).expanduser().resolve()
    result = adopt(repo)
    install_hook(repo)
    if args.json:
        print(json.dumps({"repo": str(repo), **result, "hook": str(hook_path(repo))}, ensure_ascii=False))
        return 0
    print(f"已上锁：{repo}")
    print(f"  基线：{result['managed']} 个受管文件写入 {LOCK_REL}")
    print(f"  hook：{hook_path(repo)}")
    print("  权限：受管文件已设为 0444，只有 amem 写入后会回设只读")
    return 0


def _cmd_adopt(args: argparse.Namespace) -> int:
    repo = Path(resolve_repo(args.memory_repo)).expanduser().resolve()
    result = adopt(repo)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
        return 0
    print(f"已重新登记基线：{result['managed']} 个受管文件")
    return 0


def _cmd_allow(args: argparse.Namespace) -> int:
    result = allow(Path(resolve_repo(args.memory_repo)), args.path)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
        return 0
    print(f"已放行：{result['path']}（{result['sha256'][:12]}…）")
    return 0


def _cmd_unlock(args: argparse.Namespace) -> int:
    result = unlock(Path(resolve_repo(args.memory_repo)), keep=args.keep)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
        return 0
    print(f"已移除写入锁：hook={result['hook_removed']} 基线保留={result['baseline_kept']}")
    return 0


def _cmd_verify_staged(args: argparse.Namespace) -> int:
    # hook 在仓库根执行；未显式指定时以当前工作目录为准，
    # 绝不能回落到默认 ~/agent-memory（那会校验错仓库并静默放行）。
    repo = args.memory_repo or str(Path.cwd())
    ok, message = verify_staged(repo)
    if not ok:
        print(message, file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(prog="amem lock", usage=USAGE, add_help=True)
    sub = parser.add_subparsers(dest="command")

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        child = sub.add_parser(name, help=help_text)
        child.add_argument("--memory-repo", default=None)
        if name != "verify-staged":
            child.add_argument("--json", action="store_true")
        return child

    add("status", "查看锁状态")
    add("check", "校验漂移")
    add("install", "建立基线并安装 hook")
    add("adopt", "重新登记基线")
    allow_parser = add("allow", "显式放行一个手改文件")
    allow_parser.add_argument("path")
    unlock_parser = add("unlock", "移除 hook 并恢复可写")
    unlock_parser.add_argument("--keep", action="store_true")
    add("verify-staged", "校验暂存区（供 hook 调用）")

    if not argv or argv[0] in {"-h", "--help"}:
        print(USAGE)
        return 0
    args = parser.parse_args(argv)
    handlers = {
        "status": _cmd_status,
        "check": _cmd_check,
        "install": _cmd_install,
        "adopt": _cmd_adopt,
        "allow": _cmd_allow,
        "unlock": _cmd_unlock,
        "verify-staged": _cmd_verify_staged,
    }
    handler = handlers.get(args.command or "")
    if handler is None:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        return handler(args)
    except (ValueError, FileNotFoundError, OSError) as exc:
        print(f"amem lock: {exc}", file=sys.stderr)
        return 1
