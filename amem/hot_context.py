"""Opt-in local hot context, separate from the durable knowledge store."""
from __future__ import annotations

import argparse
import json
import hmac
import secrets
import os
from pathlib import Path
import socket
from socketserver import StreamRequestHandler, UnixStreamServer
import stat
import time

LIMIT = 32768
TTL = 86400
TERMINAL = {"done", "failed", "canceled"}


class Context:
    def __init__(self, snapshot, clock=time.time):
        self.snapshot = snapshot
        self.clock = clock
        self.rows = json.loads(snapshot.read_text()) if snapshot.exists() else {}

    def request(self, p):
        now = self.clock()
        retained = {k for k, v in self.rows.items()
                    if not v.get("expires") or v["expires"] > now}
        frontier = list(retained)
        while frontier:
            row = self.rows[frontier.pop()]
            if row["parent_task_id"]:
                ancestor = json.dumps([row["workspace"], row["parent_task_id"]])
                if ancestor in self.rows and ancestor not in retained:
                    retained.add(ancestor)
                    frontier.append(ancestor)
        self.rows = {k: v for k, v in self.rows.items() if k in retained}
        task, workspace = p["task_id"], p["workspace"]
        if not isinstance(task, str) or not isinstance(workspace, str) or not task or not workspace:
            raise ValueError("task and workspace required")
        key = json.dumps([workspace, task])
        existing = self.rows.get(key)
        if p["op"] == "read":
            if existing is None:
                return {"self": None, "parent": None, "children": []}
            values = list(self.rows.values())
            parent = self.rows.get(json.dumps([workspace, existing["parent_task_id"]]))
            # Never return a sibling's record, even with a forged parent argument.
            children = [v for v in values if v["workspace"] == workspace and v["parent_task_id"] == task]
            return {"self": existing,
                    "parent": {k: parent.get(k, "") for k in ("task_id", "status", "shared")} if parent else None,
                    "children": [{k: c.get(k, "") for k in ("task_id", "status", "receipt", "shared")} for c in children]}
        if p["op"] != "publish":
            raise ValueError("unknown operation")
        parent = p.get("parent_task_id")
        if parent == task or (p.get("is_child") and not parent):
            raise ValueError("invalid parent")
        root = task
        if parent:
            ancestor = self.rows.get(json.dumps([workspace, parent]))
            if not ancestor:
                raise ValueError("parent not registered in workspace")
            root = ancestor["root_task_id"]
        if existing and (existing["parent_task_id"], existing["root_task_id"]) != (parent, root):
            raise ValueError("task ancestry is immutable")
        revision = p["revision"]
        if not isinstance(revision, str) or not revision:
            raise ValueError("revision required")
        if existing and revision <= existing["revision"]:
            return {"accepted": False}
        status = p["status"]
        row = {"workspace": workspace, "task_id": task, "parent_task_id": parent,
               "root_task_id": root, "status": status, "revision": revision,
               "context": str(p.get("context", ""))[:1600],
               "shared": str(p.get("shared", ""))[:800],
               "receipt": str(p.get("receipt", ""))[:800],
               "expires": now + TTL if status in TERMINAL else None}
        if len(self.rows) >= 10000 and key not in self.rows:
            raise ValueError("hot context capacity reached")
        updated = {**self.rows, key: row}
        temp = self.snapshot.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(updated, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, self.snapshot)
        self.rows = updated
        return {"accepted": True}


class Handler(StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(2)
        try:
            line = self.rfile.readline(LIMIT + 1)
            if len(line) > LIMIT:
                raise ValueError("request too large")
            payload = json.loads(line)
            if not isinstance(payload, dict) or payload.get("workspace") != self.server.workspace:
                raise ValueError("workspace not enabled")
            credential = payload.get("token")
            if not isinstance(credential, str) or not hmac.compare_digest(credential, self.server.token):
                raise ValueError("invalid credential")
            response = self.server.context.request(payload)
        except (KeyError, ValueError, TypeError, OSError):
            response = {"error": "invalid or unavailable hot context"}
        self.wfile.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")


def request(sockpath, payload, timeout=0.3):
    token = Path(sockpath).parent.joinpath("producer.token").read_text().strip()
    payload = {**payload, "token": token}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(sockpath))
        sock.sendall(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
        with sock.makefile("rb") as file:
            return json.loads(file.readline(1024 * 1024))


def serve(directory, workspace):
    import fcntl

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("hot context directory must be private and owned by the service user")
    path = directory / "hot.sock"
    with (directory / "server.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path.unlink(missing_ok=True)
        token_path = directory / "producer.token"
        if not token_path.exists():
            fd = os.open(token_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w") as file:
                file.write(secrets.token_urlsafe(32))
        with UnixStreamServer(str(path), Handler) as server:
            path.chmod(0o600)
            server.token = token_path.read_text().strip()
            server.workspace = str(Path(workspace).resolve())
            server.context = Context(directory / "recovery.json")
            try:
                server.serve_forever()
            finally:
                path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("command", choices=("serve", "read", "publish"))
    parser.add_argument("--workspace")
    parser.add_argument("--task-id")
    args = parser.parse_args()
    if args.command == "serve":
        if not args.workspace:
            parser.error("serve requires an explicit --workspace")
        serve(args.directory, args.workspace)
    elif args.command == "read":
        print(json.dumps(request(args.directory / "hot.sock", {
            "op": "read", "workspace": str(Path(args.workspace).resolve()), "task_id": args.task_id,
        }), ensure_ascii=False))
    else:
        import sys
        data = json.load(sys.stdin)
        print(json.dumps(request(args.directory / "hot.sock", {**data, "op": "publish"})))


if __name__ == "__main__":
    main()
