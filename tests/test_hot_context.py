import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import ModuleType
import unittest
from unittest import mock

import amem.hot_context as hot_context
from amem.hot_context import Context, request


def event(task, revision, parent=None, workspace="alpha", status="running"):
    return {"op": "publish", "workspace": workspace, "task_id": task,
            "revision": revision, "parent_task_id": parent, "status": status,
            "context": f"{task}-compact", "shared": f"{task}-shared", "receipt": f"{task}:{status}"}


def read(task, workspace="alpha"):
    return {"op": "read", "workspace": workspace, "task_id": task}


def windows_modules():
    win_private = ModuleType("amem.win_private")
    win_private.ensure_dir = mock.Mock()
    win_private.check = mock.Mock()
    return {"amem.win_private": win_private}


class HotTest(unittest.TestCase):
    def test_scoped_tree_replay_restore_and_expiry(self):
        with TemporaryDirectory() as tmp:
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
        with TemporaryDirectory() as tmp:
            tmp = str(Path(tmp) / "hot")
            run = [sys.executable, "-m", "amem.hot_context", "--directory", tmp]
            p = subprocess.Popen(run + ["serve", "--workspace", tmp])
            try:
                path = Path(tmp) / "hot.sock"
                port_path = Path(tmp) / "hot.port"
                for _ in range(500):
                    if path.exists() or port_path.exists():
                        break
                    if p.poll() is not None:
                        self.fail("hot daemon exited during startup")
                    time.sleep(0.01)
                else:
                    self.fail("hot daemon did not start")
                request(path, event("parent", "001", workspace=str(Path(tmp).resolve())))
                self.assertIn("error", request(path, read("parent", "/other")))
                out = subprocess.check_output(run + ["read", "--workspace", tmp, "--task-id", "parent"])
                self.assertIn(b"parent-compact", out)
                if os.name != "nt":
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            finally:
                p.terminate()
                p.wait()
            p = subprocess.Popen(run + ["serve", "--workspace", tmp])
            try:
                for _ in range(500):
                    try:
                        result = request(path, read("parent", str(Path(tmp).resolve())))
                        break
                    except (OSError, ValueError):
                        if p.poll() is not None:
                            self.fail("hot daemon exited during restart")
                        time.sleep(0.01)
                else:
                    self.fail("hot daemon did not restart")
                self.assertEqual(result["self"]["context"], "parent-compact")
            finally:
                p.terminate()
                p.wait()

    def test_windows_prefers_af_unix_when_available(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            modules = windows_modules()
            unix_server = mock.MagicMock()
            unix_server.return_value.__enter__.side_effect = RuntimeError("stop after binding")
            tcp_server = mock.Mock()
            with mock.patch.dict(sys.modules, modules), \
                    mock.patch.object(hot_context, "_WINDOWS", True), \
                    mock.patch.object(hot_context, "_supports_af_unix", return_value=True), \
                    mock.patch.object(hot_context, "UnixStreamServer", unix_server), \
                    mock.patch.object(hot_context, "TCPServer", tcp_server):
                with self.assertRaisesRegex(RuntimeError, "stop after binding"):
                    hot_context.serve(directory, tmp)
            unix_server.assert_called_once_with(str(directory / "hot.sock"), hot_context.Handler)
            tcp_server.assert_not_called()

    def test_windows_rejects_insecure_directory_before_lock_or_bind(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            modules = windows_modules()
            win_private = modules["amem.win_private"]
            win_private.check.side_effect = OSError("insecure directory ACL")
            with mock.patch.dict(sys.modules, modules), \
                    mock.patch.object(hot_context, "_WINDOWS", True), \
                    mock.patch.object(hot_context, "TCPServer") as tcp_server:
                with self.assertRaisesRegex(OSError, "insecure directory ACL"):
                    hot_context.serve(directory, tmp)
            win_private.ensure_dir.assert_called_once_with(directory)
            win_private.check.assert_any_call(directory, directory=True)
            tcp_server.assert_not_called()
            self.assertFalse((directory / "server.lock").exists())

    def test_windows_loopback_fallback_is_scoped_and_authenticated(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            modules = windows_modules()
            servers = []
            serving = threading.Event()
            errors = []
            base_server = hot_context.TCPServer

            class CapturingServer(base_server):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    servers.append(self)

                def serve_forever(self, *args, **kwargs):
                    serving.set()
                    return super().serve_forever(*args, **kwargs)

            def run_server():
                try:
                    hot_context.serve(directory, tmp)
                except Exception as exc:
                    errors.append(exc)

            with mock.patch.dict(sys.modules, modules), \
                    mock.patch.object(hot_context, "_WINDOWS", True), \
                    mock.patch.object(hot_context, "_supports_af_unix", return_value=False), \
                    mock.patch.object(hot_context, "TCPServer", CapturingServer):
                thread = threading.Thread(target=run_server, daemon=True)
                thread.start()
                try:
                    port_path = directory / "hot.port"
                    for _ in range(500):
                        if port_path.exists():
                            break
                        if errors:
                            self.fail(f"loopback server failed: {errors[0]}")
                        time.sleep(0.01)
                    else:
                        self.fail("loopback server did not publish its endpoint")
                    workspace = str(directory.resolve())
                    result = request(directory / "hot.sock", event("parent", "001", workspace=workspace))
                    self.assertTrue(result["accepted"])
                    self.assertEqual(servers[0].server_address[0], "127.0.0.1")
                    self.assertFalse((directory / "hot.sock").exists())

                    bad = event("intruder", "001", workspace=workspace)
                    bad["token"] = "wrong token"
                    port = int(port_path.read_text())
                    with socket.create_connection(("127.0.0.1", port), timeout=1) as connection:
                        connection.sendall(json.dumps(bad).encode() + b"\n")
                        with connection.makefile("rb") as file:
                            response = json.loads(file.readline(1024 * 1024))
                    self.assertIn("error", response)
                    restored = request(directory / "hot.sock", read("parent", workspace))
                    self.assertEqual(restored["self"]["context"], "parent-compact")
                    self.assertIsNone(request(directory / "hot.sock", read("intruder", workspace))["self"])
                finally:
                    if servers and serving.wait(2):
                        servers[0].shutdown()
                    thread.join(timeout=2)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                self.assertFalse((directory / "hot.port").exists())

            win_private = modules["amem.win_private"]
            win_private.ensure_dir.assert_called_once_with(directory)
            win_private.check.assert_any_call(directory, directory=True)
