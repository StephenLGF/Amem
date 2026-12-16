"""Cross-platform file locking, read-only writes, and Git Bash hook tests."""

from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import amem.file_lock as file_lock_module
from amem.file_lock import FileLock
from amem.lock import HOOK_SCRIPT, READONLY_MODE, adopt, check, install_hook
from amem.store import atomic_write_text

ROOT = Path(__file__).resolve().parents[1]


def _remove_tree(path: Path) -> None:
    if not path.exists():
        return
    for candidate in path.rglob("*"):
        if candidate.is_file():
            try:
                candidate.chmod(0o644)
            except OSError:
                pass
    shutil.rmtree(path)


def _environment() -> dict[str, str]:
    env = dict(os.environ)
    pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + pythonpath if pythonpath else "")
    return env


def _probe(lock_path: Path) -> str:
    code = """
import sys
from amem.file_lock import FileLock
lock = FileLock(sys.argv[1])
if lock.acquire(blocking=False):
    lock.release()
    print("acquired")
else:
    print("busy")
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(lock_path)],
        capture_output=True,
        text=True,
        env=_environment(),
        timeout=10,
        check=False,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


class TempDirTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp())
        self.addCleanup(_remove_tree, self.temp)


class FileLockTests(TempDirTests):
    def test_nested_instances_hold_until_outermost_release(self) -> None:
        path = self.temp / "nested.lock"
        with FileLock(path) as outer:
            with FileLock(path, blocking=False) as inner:
                self.assertTrue(outer.locked)
                self.assertTrue(inner.locked)
                self.assertEqual(_probe(path), "busy")
            self.assertTrue(outer.locked)
            self.assertFalse(inner.locked)
            self.assertEqual(_probe(path), "busy")
        self.assertFalse(outer.locked)
        self.assertEqual(_probe(path), "acquired")

    def test_nonblocking_contention_and_release_across_processes(self) -> None:
        path = self.temp / "nonblocking.lock"
        with FileLock(path):
            self.assertEqual(_probe(path), "busy")
        self.assertEqual(_probe(path), "acquired")

    def test_blocking_child_waits_for_parent_release(self) -> None:
        path = self.temp / "blocking.lock"
        ready = self.temp / "ready"
        acquired = self.temp / "acquired"
        code = """
import sys
from pathlib import Path
from amem.file_lock import FileLock
Path(sys.argv[2]).write_text("ready", encoding="utf-8")
with FileLock(sys.argv[1]):
    Path(sys.argv[3]).write_text("acquired", encoding="utf-8")
"""
        parent = FileLock(path)
        self.assertTrue(parent.acquire())
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", code, str(path), str(ready), str(acquired)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_environment(),
        )
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists(), "child did not reach the blocking acquire")
            self.assertFalse(acquired.exists())
            self.assertIsNone(child.poll())
        finally:
            parent.release()
        try:
            stdout, stderr = child.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            self.fail("child did not acquire the lock after parent release")
        self.assertEqual(child.returncode, 0, stdout + stderr)
        self.assertEqual(acquired.read_text(encoding="utf-8"), "acquired")

    def test_windows_busy_first_byte_is_contention(self) -> None:
        with mock.patch.object(file_lock_module, "_prepare_fd",
                               side_effect=PermissionError(errno.EACCES, "busy")):
            self.assertFalse(file_lock_module._lock_windows(99, blocking=False))

    def test_windows_nonblocking_and_indefinite_blocking_primitives(self) -> None:
        class FakeMsvcrt:
            LK_LOCK = 1
            LK_NBLCK = 2

            def __init__(self) -> None:
                self.failures = 0
                self.calls = []

            def locking(self, fd: int, mode: int, size: int) -> None:
                self.calls.append((mode, size, os.lseek(fd, 0, os.SEEK_CUR)))
                if self.failures:
                    self.failures -= 1
                    raise OSError(errno.EACCES, "locked")

        path = self.temp / "windows.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        fake = FakeMsvcrt()
        try:
            os.write(fd, b"\0")
            with mock.patch.object(file_lock_module, "msvcrt", fake, create=True), mock.patch.object(
                file_lock_module.time, "sleep", return_value=None,
            ) as sleep:
                fake.failures = 1
                self.assertFalse(file_lock_module._lock_windows(fd, blocking=False))
                self.assertEqual(fake.calls[-1][0], fake.LK_NBLCK)
                fake.failures = 2
                self.assertTrue(file_lock_module._lock_windows(fd, blocking=True))
                self.assertEqual(sleep.call_count, 2)
                self.assertTrue(all(call[0] == fake.LK_LOCK for call in fake.calls[1:]))
                self.assertTrue(all(call[1:] == (1, 0) for call in fake.calls))
        finally:
            os.close(fd)


class ReadonlyWriteTests(TempDirTests):
    def test_readonly_managed_file_can_be_rewritten_without_losing_guard(self) -> None:
        repo = self.temp / "agent-memory"
        repo.mkdir()
        memory = repo / "MEMORY.md"
        memory.write_text("# before\n", encoding="utf-8")
        adopt(repo)

        atomic_write_text(memory, "# first\n")
        self.assertEqual(memory.read_text(encoding="utf-8"), "# first\n")
        self.assertEqual(stat.S_IMODE(memory.stat().st_mode), READONLY_MODE)
        atomic_write_text(memory, "# second\n")
        self.assertEqual(memory.read_text(encoding="utf-8"), "# second\n")
        self.assertEqual(stat.S_IMODE(memory.stat().st_mode), READONLY_MODE)
        self.assertTrue(check(repo)["ok"])

    def test_atomic_write_preserves_unmanaged_readonly_mode(self) -> None:
        target = self.temp / "plain.txt"
        target.write_text("before", encoding="utf-8")
        target.chmod(READONLY_MODE)
        atomic_write_text(target, "after")
        self.assertEqual(target.read_text(encoding="utf-8"), "after")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), READONLY_MODE)


class HookTests(TempDirTests):
    def test_hook_uses_lf_and_converts_git_bash_repo_path(self) -> None:
        hook = self.temp / "hooks" / "pre-commit"
        with mock.patch("amem.lock.hook_path", return_value=hook):
            install_hook(self.temp)
        raw = hook.read_bytes()
        self.assertNotIn(b"\r\n", raw)
        self.assertIn(b"cygpath -w", raw)
        self.assertIn(b"PYTHON=python", raw)
        self.assertEqual(raw.decode("utf-8"), HOOK_SCRIPT)


if __name__ == "__main__":
    unittest.main()
