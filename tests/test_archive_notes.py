"""Isolated integration tests for the daily archive whitelist CLI."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "automation" / "archive_notes.py"
HASH_NOTE = "knowledge/extracted/0123456789abcdef.md"


class ArchiveNotesCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="archive-notes-test-"))
        self.addCleanup(lambda: shutil.rmtree(self.temp, ignore_errors=True))
        self.home = self.temp / "home"
        self.repo = self.temp / "memory-repo"
        self.home.mkdir()
        self.repo.mkdir()
        self.env = self._isolated_env()
        self._git("init", "-q", "-b", "main")

    def _isolated_env(self) -> dict[str, str]:
        env = dict(os.environ)
        for key in list(env):
            if key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")) or key in {
                "GIT_COMMON_DIR",
                "GIT_CONFIG_COUNT",
                "GIT_CONFIG_PARAMETERS",
                "GIT_DIR",
                "GIT_INDEX_FILE",
                "GIT_WORK_TREE",
            }:
                env.pop(key, None)
        env.update(
            {
                "HOME": str(self.home),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": str(self.home / "global-gitconfig"),
                "GIT_PAGER": "cat",
                "GIT_AUTHOR_NAME": "Archive Test",
                "GIT_AUTHOR_EMAIL": "archive@example.test",
                "GIT_COMMITTER_NAME": "Archive Test",
                "GIT_COMMITTER_EMAIL": "archive@example.test",
                "PYTHONDONTWRITEBYTECODE": "1",
                "XDG_CONFIG_HOME": str(self.home / "xdg"),
            }
        )
        return env

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            capture_output=True,
            env=self.env,
            text=True,
            check=False,
        )
        if check and result.returncode != 0:
            self.fail(f"git {' '.join(args)} failed\nstdout={result.stdout}\nstderr={result.stderr}")
        return result

    def _git_lines(self, *args: str) -> list[str]:
        output = self._git(*args).stdout
        return [line for line in output.splitlines() if line]

    def _commit_all(self, message: str = "initial") -> str:
        self._git("add", "-A")
        self._git("commit", "-qm", message)
        return self._git("rev-parse", "HEAD").stdout.strip()

    def _write(self, relative: str, text: str) -> Path:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--repo", str(self.repo), *args],
            capture_output=True,
            env=self.env,
            text=True,
            check=False,
        )

    def _install_amem(self, exit_code: int = 0) -> Path:
        binary = self.home / ".local" / "bin" / "amem"
        binary.parent.mkdir(parents=True, exist_ok=True)
        log = self.temp / "amem-lock.log"
        binary.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
            f"exit {exit_code}\n",
            encoding="utf-8",
        )
        binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
        return log

    def _install_pre_commit(self, exit_code: int = 0) -> tuple[Path, Path]:
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        captured = self.temp / "hook-staged.txt"
        hook.write_text(
            "#!/bin/sh\n"
            f"git diff --cached --name-only --no-renames > {shlex.quote(str(captured))}\n"
            f"exit {exit_code}\n",
            encoding="utf-8",
        )
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
        return hook, captured

    def _symlink(self, relative: str, target: str) -> Path:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.symlink_to(target)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        return path

    def test_preview_is_default_and_leaves_everything_untouched(self) -> None:
        self._write("README.md", "base\n")
        head = self._commit_all()
        safe_daily = self._write("daily/2026-01-02.md", "# day\n")
        safe_note = self._write(HASH_NOTE, "# note\n")
        self._write("daily/2026-13-01.md", "invalid date\n")
        self._write("knowledge/extracted/not-a-hash.md", "invalid hash\n")
        self._write("other.md", "outside whitelist\n")
        self._write("daily/2026-01-05.md", "api_key = \"test-secret-value\"\n")
        self._symlink("daily/2026-01-04.md", "../outside.md")
        self._write("outside.md", "target\n")
        staged = self._write("daily/2026-01-06.md", "already staged\n")
        self._git("add", staged.relative_to(self.repo).as_posix())
        lock_log = self._install_amem()
        _, hook_capture = self._install_pre_commit()
        before_status = self._git("status", "--porcelain=v1", "--untracked-files=all").stdout

        result = self._run_cli()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"PREVIEW {safe_daily.relative_to(self.repo).as_posix()}", result.stdout)
        self.assertIn(f"PREVIEW {safe_note.relative_to(self.repo).as_posix()}", result.stdout)
        self.assertIn("Preview only", result.stdout)
        self.assertNotIn("daily/2026-13-01.md", result.stdout + result.stderr)
        self.assertIn("daily/2026-01-05.md: suspected credential", result.stdout)
        self.assertIn("daily/2026-01-04.md: link", result.stdout)
        self.assertIn("daily/2026-01-06.md: already staged", result.stdout)
        self.assertNotIn("other.md", result.stdout)
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), head)
        self.assertEqual(
            self._git("status", "--porcelain=v1", "--untracked-files=all").stdout,
            before_status,
        )
        self.assertFalse(lock_log.exists())
        self.assertFalse(hook_capture.exists())
        self.assertFalse((self.home / "global-gitconfig").exists())

    def test_apply_commits_only_whitelist_and_preserves_staged_and_other_changes(self) -> None:
        self._write("staged.txt", "base staged\n")
        self._write("unstaged.txt", "base unstaged\n")
        self._write(HASH_NOTE, "old note\n")
        self._write("daily/2026-01-03.md", "old managed\n")
        self._write("daily/2026-01-07.md", "deleted managed\n")
        head = self._commit_all()
        self.assertNotEqual(head, "")

        selected_daily = self._write("daily/2026-01-02.md", "new daily\n")
        self._write(HASH_NOTE, "new note\n")
        self._write("unstaged.txt", "still unstaged\n")
        self._write("staged.txt", "pre-existing staged\n")
        self._git("add", "staged.txt")
        self._write("daily/2026-01-03.md", "pre-existing managed staged\n")
        self._git("add", "daily/2026-01-03.md")
        (self.repo / "daily/2026-01-07.md").unlink()
        lock_log = self._install_amem()
        hook, hook_capture = self._install_pre_commit()
        hook_before = hook.read_bytes()

        result = self._run_cli("--apply")

        self.assertEqual(result.returncode, 0, result.stderr)
        new_head = self._git("rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(new_head, head)
        self.assertEqual(
            set(self._git_lines("show", "--pretty=format:", "--name-only", "HEAD")),
            {selected_daily.relative_to(self.repo).as_posix(), HASH_NOTE},
        )
        self.assertEqual(
            set(self._git_lines("diff", "--cached", "--name-only")),
            {"staged.txt", "daily/2026-01-03.md"},
        )
        self.assertEqual(self._git("diff", "--name-only").stdout.splitlines(), ["daily/2026-01-07.md", "unstaged.txt"])
        self.assertEqual(self._git("show", "HEAD:daily/2026-01-02.md").stdout, "new daily\n")
        self.assertEqual(self._git("show", f"HEAD:{HASH_NOTE}").stdout, "new note\n")
        self.assertEqual(self._git("show", ":staged.txt").stdout, "pre-existing staged\n")
        self.assertEqual(
            lock_log.read_text(encoding="utf-8").splitlines(),
            [f"lock check --memory-repo {self.repo}"],
        )
        self.assertEqual(
            hook_capture.read_text(encoding="utf-8").splitlines(),
            ["daily/2026-01-02.md", HASH_NOTE],
        )
        self.assertEqual(hook.read_bytes(), hook_before)
        self.assertIn("not pushed", result.stdout)
        self.assertFalse((self.home / "global-gitconfig").exists())

    def test_lock_check_failure_stops_before_hook_or_commit(self) -> None:
        self._write("README.md", "base\n")
        head = self._commit_all()
        self._write("daily/2026-01-02.md", "managed candidate\n")
        self._install_amem(exit_code=7)
        _, hook_capture = self._install_pre_commit()
        before_status = self._git("status", "--porcelain=v1", "--untracked-files=all").stdout

        result = self._run_cli("--apply")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("amem lock check failed", result.stderr)
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), head)
        self.assertEqual(
            self._git("status", "--porcelain=v1", "--untracked-files=all").stdout,
            before_status,
        )
        self.assertFalse(hook_capture.exists())

    def test_pre_commit_failure_is_not_bypassed(self) -> None:
        self._write("staged.txt", "base\n")
        self._write(HASH_NOTE, "old\n")
        head = self._commit_all()
        self._write(HASH_NOTE, "new\n")
        self._write("staged.txt", "keep staged\n")
        self._git("add", "staged.txt")
        self._install_amem()
        _, hook_capture = self._install_pre_commit(exit_code=3)

        result = self._run_cli("--apply")

        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(hook_capture.exists())
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), head)
        self.assertEqual(self._git_lines("diff", "--cached", "--name-only"), ["staged.txt"])
        self.assertEqual(self._git_lines("diff", "--name-only"), [HASH_NOTE])

    def test_apply_skips_deletions_links_and_credentials_without_committing(self) -> None:
        self._write("daily/2026-01-07.md", "old daily\n")
        self._write(HASH_NOTE, "old note\n")
        head = self._commit_all()
        (self.repo / "daily/2026-01-07.md").unlink()
        self._write("knowledge/extracted/fedcba9876543210.md", "-----BEGIN PRIVATE KEY-----\nsecret\n")
        self._write("daily/2026-01-05.md", "password: test-secret-value\n")
        self._write("daily/2026-01-08.md", "AMEM_API_KEY=short-test-value\n")
        self._write("daily/2026-01-09.md", "密钥：测试值\n")
        self._symlink("daily/2026-01-04.md", "../outside.md")

        result = self._run_cli("--apply")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("daily/2026-01-07.md: deleted", result.stdout)
        self.assertIn("daily/2026-01-04.md: link", result.stdout)
        self.assertIn("daily/2026-01-05.md: suspected credential", result.stdout)
        self.assertIn("daily/2026-01-08.md: suspected credential", result.stdout)
        self.assertIn("daily/2026-01-09.md: suspected credential", result.stdout)
        self.assertIn("knowledge/extracted/fedcba9876543210.md: suspected credential", result.stdout)
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), head)
        self.assertEqual(self._git_lines("diff", "--cached", "--name-only"), [])


if __name__ == "__main__":
    unittest.main()
