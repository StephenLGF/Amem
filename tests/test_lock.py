"""受管记忆写入锁：基线登记、只读权限、漂移检测与 pre-commit 拦截。"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from amem.lock import (
    LOCK_REL,
    READONLY_MODE,
    adopt,
    allow,
    check,
    install_hook,
    is_managed_rel,
    lock_path,
    managed_paths,
    unlock,
    verify_staged,
)
from amem.store import log_daily_progress

AMEM_ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)


class ManagedPathTests(unittest.TestCase):
    def test_managed_ranges_cover_knowledge_files_only(self) -> None:
        managed = [
            "MEMORY.md",
            "learnings.md",
            "docs/INDEX.md",
            "docs/refs/ptm-business.md",
            "daily/2026-12-14.md",
            "projects/amem.md",
            "projects/plugin-test-manager/dji-contract.md",
        ]
        not_managed = [
            "AGENTS.md",
            "daily/archive/2026-12-14.md",
            "history/dsh/2026-12-14-abc.md",
            "tasks/1.md",
            "docs/notes.txt",
        ]
        for rel in managed:
            self.assertTrue(is_managed_rel(rel), rel)
        for rel in not_managed:
            self.assertFalse(is_managed_rel(rel), rel)


class LockRepoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp())
        self.repo = self.home / "agent-memory"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "t@t.test")
        _git(self.repo, "config", "user.name", "tester")
        (self.repo / "MEMORY.md").write_text("# Memory\n\n## 索引\n", encoding="utf-8")
        (self.repo / "daily").mkdir()
        _git(self.repo, "add", "MEMORY.md")
        _git(self.repo, "commit", "-qm", "init")

    def tearDown(self) -> None:
        for path in self.repo.rglob("*"):
            if path.is_file():
                try:
                    path.chmod(0o644)
                except OSError:
                    pass

    def _daily(self, title: str, key: str) -> dict:
        return log_daily_progress(
            title=title,
            summary="内容",
            status="done",
            agent="test",
            key=key,
            date="2026-12-14",
            memory_repo=self.repo,
        )

    def _make_writable(self, rel: str) -> Path:
        path = self.repo / rel
        path.chmod(0o644)
        return path

    def test_install_creates_baseline_and_readonly_files(self) -> None:
        result = adopt(self.repo)
        self.assertGreaterEqual(result["managed"], 1)
        install_hook(self.repo)
        self.assertTrue(lock_path(self.repo).exists())
        baseline = json.loads(lock_path(self.repo).read_text(encoding="utf-8"))
        self.assertIn("MEMORY.md", baseline["files"])
        self.assertEqual(stat.S_IMODE((self.repo / "MEMORY.md").stat().st_mode), READONLY_MODE)
        self.assertTrue((self.repo / ".git" / "hooks" / "pre-commit").exists())

    def test_store_write_updates_baseline_and_stays_clean(self) -> None:
        adopt(self.repo)
        install_hook(self.repo)
        self._daily("第一件事", "k1")
        report = check(self.repo)
        self.assertTrue(report["locked"])
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["permission"], [])
        daily = sorted(managed_paths(self.repo))
        self.assertIn("daily/2026-12-14.md", daily)
        self.assertEqual(stat.S_IMODE((self.repo / daily[-1]).stat().st_mode), READONLY_MODE)

    def test_manual_edit_is_detected_and_staged_commit_is_blocked(self) -> None:
        adopt(self.repo)
        install_hook(self.repo)
        self._daily("第一件事", "k1")
        rel = "daily/2026-12-14.md"
        path = self._make_writable(rel)
        path.write_text(path.read_text(encoding="utf-8") + "- 手写注入\n", encoding="utf-8")
        report = check(self.repo)
        self.assertIn(rel, report["modified"])
        _git(self.repo, "add", rel)
        ok, message = verify_staged(self.repo)
        self.assertFalse(ok)
        self.assertIn("手改绕过 CLI", message)
        commit = _git(self.repo, "commit", "-m", "hand edit")
        self.assertNotEqual(commit.returncode, 0, commit.stdout + commit.stderr)

    def test_allow_registers_manual_change(self) -> None:
        adopt(self.repo)
        install_hook(self.repo)
        self._daily("第一件事", "k1")
        rel = "daily/2026-12-14.md"
        path = self._make_writable(rel)
        path.write_text(path.read_text(encoding="utf-8") + "- 人工放行\n", encoding="utf-8")
        allow(self.repo, rel)
        self.assertTrue(check(self.repo)["ok"])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), READONLY_MODE)
        _git(self.repo, "add", rel)
        commit = _git(self.repo, "commit", "-m", "allowed edit")
        self.assertEqual(commit.returncode, 0, commit.stderr)

    def test_unlocked_repo_keeps_legacy_behaviour(self) -> None:
        self._daily("未上锁", "k1")
        report = check(self.repo)
        self.assertFalse(report["locked"])
        self.assertTrue(report["ok"])
        rel = "daily/2026-12-14.md"
        self._make_writable(rel).write_text("# 任意内容\n", encoding="utf-8")
        ok, _ = verify_staged(self.repo)
        self.assertTrue(ok)

    def test_unlock_removes_hook_and_restores_writable(self) -> None:
        adopt(self.repo)
        install_hook(self.repo)
        result = unlock(self.repo)
        self.assertTrue(result["hook_removed"])
        self.assertFalse((self.repo / ".git" / "hooks" / "pre-commit").exists())
        self.assertFalse(lock_path(self.repo).exists())
        self.assertNotEqual(stat.S_IMODE((self.repo / "MEMORY.md").stat().st_mode), READONLY_MODE)
        self.assertTrue((self.repo / LOCK_REL).parent.exists())

    def test_refuses_to_lock_amem_source_repository(self) -> None:
        program = self.home / "memory-cli"
        (program / "amem").mkdir(parents=True)
        (program / "amem" / "__init__.py").write_text("", encoding="utf-8")
        (program / "amem" / "cli.py").write_text("", encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            adopt(program)
        self.assertIn("源码仓库", str(ctx.exception))
        self.assertFalse(lock_path(program).exists())

    def test_code_files_never_enter_the_baseline(self) -> None:
        adopt(self.repo)
        program = self.repo / "sessions" / "harness.py"
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_text("print('hi')\n", encoding="utf-8")
        from amem.lock import record_write_for_path, managed_paths

        record_write_for_path(program)
        baseline = json.loads(lock_path(self.repo).read_text(encoding="utf-8"))
        self.assertNotIn("sessions/harness.py", baseline["files"])
        self.assertEqual(stat.S_IMODE(program.stat().st_mode), 0o644)
        self.assertNotIn("sessions/harness.py", managed_paths(self.repo))

    def test_check_without_argument_uses_amem_repo_env(self) -> None:
        adopt(self.repo)
        previous = os.environ.get("AMEM_REPO")
        os.environ["AMEM_REPO"] = str(self.repo)
        try:
            report = check()
        finally:
            if previous is None:
                os.environ.pop("AMEM_REPO", None)
            else:
                os.environ["AMEM_REPO"] = previous
        self.assertEqual(report["repo"], str(self.repo.resolve()))
        self.assertTrue(report["locked"], report)


class LockCliTests(unittest.TestCase):
    def test_cli_lock_status_check_and_install(self) -> None:
        home = Path(tempfile.mkdtemp())
        repo = home / "agent-memory"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "t@t.test")
        _git(repo, "config", "user.name", "tester")
        (repo / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
        _git(repo, "add", "MEMORY.md")
        _git(repo, "commit", "-qm", "init")
        env = dict(os.environ, HOME=str(home), PYTHONPATH=str(AMEM_ROOT))
        base = [sys.executable, "-B", "-m", "amem", "lock"]
        status = subprocess.run(
            [*base, "status", "--memory-repo", str(repo), "--json"],
            capture_output=True, text=True, env=env, check=False,
        )
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertFalse(json.loads(status.stdout)["locked"])
        install = subprocess.run(
            [*base, "install", "--memory-repo", str(repo), "--json"],
            capture_output=True, text=True, env=env, check=False,
        )
        self.assertEqual(install.returncode, 0, install.stderr)
        checked = subprocess.run(
            [*base, "check", "--memory-repo", str(repo), "--json"],
            capture_output=True, text=True, env=env, check=False,
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertTrue(json.loads(checked.stdout)["locked"])


if __name__ == "__main__":
    unittest.main()
