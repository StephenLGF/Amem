import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from amem.hot_context import Context, request


def event(task, revision, parent=None, workspace="alpha", status="running"):
    return {"op": "publish", "workspace": workspace, "task_id": task,
            "revision": revision, "parent_task_id": parent, "status": status,
            "context": f"{task}-compact", "shared": f"{task}-shared", "receipt": f"{task}:{status}"}


def read(task, workspace="alpha"):
    return {"op": "read", "workspace": workspace, "task_id": task}


class HotTest(unittest.TestCase):
    def test_scoped_tree_replay_restore_and_expiry(self):
        with TemporaryDirectory(dir="/tmp") as tmp:
            clock = [100]
            snap = Path(tmp) / "state.json"
            ctx = Context(snap, lambda: clock[0])
            ctx.request(event("parent", "001"))
            ctx.request(event("a", "002", "parent"))
            ctx.request(event("b", "003", "parent"))
            self.assertFalse(ctx.request(event("a", "002", "parent"))["accepted"])
            with self.assertRaises(ValueError):
                ctx.request(event("c", "003", "parent", "other"))
            self.assertEqual(ctx.request(read("a"))["parent"]["shared"], "parent-shared")
            self.assertEqual(ctx.request({**read("a"), "parent_task_id": "b"})["children"], [])
            self.assertIsNone(ctx.request(read("parent", "other"))["self"])
            children = ctx.request(read("parent"))["children"]
            self.assertEqual({row["task_id"] for row in children}, {"a", "b"})
            self.assertNotIn("context", children[0])
            ctx.request(event("a", "004", "parent", status="done"))
            ctx.request(event("parent", "005", status="done"))
            clock[0] += 86401
            restored = Context(snap, lambda: clock[0])
            self.assertIsNone(restored.request(read("a"))["self"])
            self.assertIsNotNone(restored.request(read("b"))["parent"])

    def test_independent_cli_processes(self):
        with TemporaryDirectory(dir="/tmp") as tmp:
            run = [sys.executable, "-m", "amem.hot_context", "--directory", tmp]
            p = subprocess.Popen(run + ["serve", "--workspace", tmp])
            try:
                path = Path(tmp) / "hot.sock"
                for _ in range(100):
                    if path.exists():
                        break
                    time.sleep(0.01)
                request(path, event("parent", "001", workspace=str(Path(tmp).resolve())))
                self.assertIn("error", request(path, read("parent", "/other")))
                out = subprocess.check_output(run + ["read", "--workspace", tmp, "--task-id", "parent"])
                self.assertIn(b"parent-compact", out)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            finally:
                p.terminate()
                p.wait()
            p = subprocess.Popen(run + ["serve", "--workspace", tmp])
            try:
                for _ in range(100):
                    try:
                        result = request(path, read("parent", str(Path(tmp).resolve())))
                        break
                    except OSError:
                        time.sleep(0.01)
                else:
                    self.fail("hot daemon did not restart")
                self.assertEqual(result["self"]["context"], "parent-compact")
            finally:
                p.terminate()
                p.wait()
