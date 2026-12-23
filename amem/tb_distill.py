"""Dispatch local cleanup and extraction through a private pool of TB workers."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import URLError
from uuid import uuid4

from amem.llm import ModelError, complete_json

# One compensation per source chunk: an initial attempt plus at most one retry.
RETRY_MAX_ATTEMPTS = 2
RETRY_BACKOFF_SECONDS = 0.5

DEFAULT_TASK_TIMEOUT = 300
MIN_TASK_TIMEOUT = 60
MAX_TASK_TIMEOUT = 1800
SUBPROCESS_TIMEOUT_GRACE_SECONDS = 15
DEFAULT_TASK_TIER = "low"
TASK_TIERS = frozenset({"high", "mid", "low"})
LOGGER = logging.getLogger(__name__)


def _task_settings() -> tuple[int, str]:
    """Resolve and validate the shared TB task timeout and tier settings."""
    raw_timeout = os.environ.get("AMEM_TB_TASK_TIMEOUT")
    timeout = DEFAULT_TASK_TIMEOUT
    if raw_timeout is not None:
        try:
            configured_timeout = int(raw_timeout)
        except (TypeError, ValueError):
            LOGGER.warning(
                "AMEM_TB_TASK_TIMEOUT=%r 非法（必须是整数秒），回退默认值 %d",
                raw_timeout, DEFAULT_TASK_TIMEOUT,
            )
        else:
            timeout = max(MIN_TASK_TIMEOUT, min(MAX_TASK_TIMEOUT, configured_timeout))
            if timeout != configured_timeout:
                LOGGER.warning(
                    "AMEM_TB_TASK_TIMEOUT=%r 超出范围 %d-%d，钳制为 %d",
                    raw_timeout, MIN_TASK_TIMEOUT, MAX_TASK_TIMEOUT, timeout,
                )

    raw_tier = os.environ.get("AMEM_TB_TASK_TIER")
    if raw_tier is None:
        tier = DEFAULT_TASK_TIER
    elif raw_tier in TASK_TIERS:
        tier = raw_tier
    else:
        tier = DEFAULT_TASK_TIER
        LOGGER.warning(
            "AMEM_TB_TASK_TIER=%r 非法（只允许 high/mid/low），回退默认值 %s",
            raw_tier, DEFAULT_TASK_TIER,
        )
    return timeout, tier


_TRANSIENT_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
_PERMANENT_MARKERS = (
    "401", "403", "unauthorized", "forbidden", "无权限", "权限",
    "证据", "不实", "evidence", "结构", "schema", "不合规", "格式",
    "无效", "缺少", "必须", "malformed", "invalid", "missing", "unexpected",
    "api key", "凭据", "认证", "配置",
)
_TRANSIENT_MARKERS = (
    "timeout", "timed out", "超时", "429", "too many requests", "rate limit",
    "temporar", "临时", "繁忙", "频繁", "限流", "unavailable", "不可用",
    "http 500", "http 502", "http 503", "http 504", "internal server error",
    "502", "503", "504", "bad gateway", "网关", "connection reset",
    "connection refused", "连接拒绝", "连接重置", "overload", "try again", "稍后",
)


def _exception_chain(exc: BaseException):
    """Walk wrapped causes so a status code survives the model adapter."""
    pending = [exc]
    seen = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        elif current.__context__ is not None:
            pending.append(current.__context__)


def is_transient_failure(exc: BaseException) -> bool:
    """Only explicit timeouts, 429, or temporary service faults are retryable."""
    if not isinstance(exc, BaseException):
        return False
    override = getattr(exc, "transient", None)
    if isinstance(override, bool):
        return override
    chain = tuple(_exception_chain(exc))
    for item in chain:
        code = getattr(item, "code", None)
        try:
            code = int(code) if code is not None else None
        except (TypeError, ValueError):
            code = None
        if code is not None:
            if code in _TRANSIENT_STATUS:
                return True
            if 400 <= code < 500:
                return False
    for item in chain:
        if isinstance(item, (TimeoutError, subprocess.TimeoutExpired)):
            return True
        if isinstance(item, URLError):
            reason = getattr(item, "reason", None)
            if isinstance(reason, (TimeoutError, subprocess.TimeoutExpired)):
                return True
            detail = str(reason).casefold()
            if "timeout" in detail or "timed out" in detail:
                return True
    text = str(exc).casefold()
    if any(marker in text for marker in _PERMANENT_MARKERS):
        return False
    return any(marker in text for marker in _TRANSIENT_MARKERS)


def retry_transient(call: Callable[[], dict], *, max_attempts: int = RETRY_MAX_ATTEMPTS,
                    backoff: float = RETRY_BACKOFF_SECONDS, sleep=None) -> dict:
    """Run one chunk with a bounded, short-delay recovery for transient faults."""
    if max_attempts < 1:
        raise ValueError("max_attempts 至少为 1")
    waiter = time.sleep if sleep is None else sleep
    first_failure = None
    for attempt in range(1, max_attempts + 1):
        try:
            return call()
        except Exception as exc:
            if not is_transient_failure(exc):
                if first_failure is None:
                    raise
                error = ModelError(
                    f"模型调用重试后失败；首次：{first_failure}；末次：{exc}"
                )
                error.transient = False
                raise error from exc
            if attempt == max_attempts:
                if first_failure is None:
                    raise
                error = ModelError(
                    f"模型调用连续 {max_attempts} 次失败；首次：{first_failure}；末次：{exc}"
                )
                error.transient = False
                raise error from exc
            first_failure = exc
            waiter(backoff)
    raise AssertionError("不可达")


@contextmanager
def tb_task_pool(concurrency: int):
    task_timeout, task_tier = _task_settings()
    executable = shutil.which("tb") or str(Path.home() / ".local/bin/tb")
    jobs: dict[str, Callable[[], dict]] = {}
    failures: dict[str, tuple[str, bool]] = {}
    key = uuid4().hex

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != f"Bearer {key}":
                self.send_error(403)
                return
            try:
                prompt = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"][-1]["content"]
                job_id = next(line.removeprefix("AMEM_JOB=") for line in prompt.splitlines() if line.startswith("AMEM_JOB="))
                action = jobs[job_id]
            except (ValueError, KeyError, TypeError, StopIteration):
                self.send_error(400, "unknown amem task")
                return
            try:
                answer = action()
            except Exception as exc:
                detail = str(exc) if isinstance(exc, ModelError) else type(exc).__name__
                failures[job_id] = (detail, is_transient_failure(exc))
                self.send_error(502, "amem task failed")
                return
            payload = json.dumps({"choices": [{"message": {"content": json.dumps(answer, ensure_ascii=False)}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, _format, *args):
            pass

    with TemporaryDirectory(prefix="amem-tb-") as directory, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        root = Path(directory)
        workspace = root / "workspace"
        workspace.mkdir()
        queue = root / "queue"
        queue.mkdir()
        (queue / "config.yaml").write_text(
            f"worker_concurrency: {concurrency}\naccept_retry_limit: 0\nworkers:\n"
            f"  {task_tier}:\n    provider: openai_compatible\n    model: amem-local-task\n"
            f"    base_url: http://127.0.0.1:{server.server_port}/v1\n    api_key_env: AMEM_TB_BRIDGE_KEY\n",
            encoding="utf-8",
        )
        env = dict(os.environ, TB_DATA_DIR=str(queue), AMEM_TB_BRIDGE_KEY=key)
        env["no_proxy"] = env["NO_PROXY"] = "127.0.0.1,localhost"

        def command(*args: str, timeout: int = 12) -> subprocess.CompletedProcess:
            try:
                return subprocess.run([executable, *args], cwd=workspace, env=env,
                                      capture_output=True, text=True, timeout=timeout)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ModelError(f"TB 命令无法完成（{type(exc).__name__}）") from exc

        def submit(title: str, action: Callable[[], dict]) -> dict:
            job_id = uuid4().hex
            jobs[job_id] = action
            try:
                result = command("run", "--tier", task_tier, "--readonly", "--title", title,
                                 "--prompt", f"AMEM_JOB={job_id}", "--timeout", str(task_timeout),
                                 "--max-result-chars", "0", "--json",
                                 timeout=task_timeout + SUBPROCESS_TIMEOUT_GRACE_SECONDS)
                response = json.loads(result.stdout)
                if not isinstance(response, dict):
                    raise ModelError("TB 任务响应必须是 JSON 对象")
                if result.returncode or response.get("status") != "done" or response.get("executor") != "openai":
                    recorded = failures.get(job_id)
                    reason = recorded[0] if recorded is not None else str(response.get("status") or "未入队")
                    error = ModelError(f"TB 任务 {response.get('id', '未取得编号')} 失败（{reason}）")
                    if recorded is not None:
                        error.transient = recorded[1]
                    raise error
                answer = json.loads(response["result"])
                if not isinstance(answer, dict):
                    raise ModelError("TB 任务结果必须是 JSON 对象")
                return answer
            except (ValueError, TypeError, KeyError) as exc:
                if isinstance(exc, ModelError):
                    raise
                raise ModelError("TB 任务响应无效") from exc
            finally:
                jobs.pop(job_id, None)
                failures.pop(job_id, None)

        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        started = False
        try:
            if command("worker", "start").returncode:
                raise ModelError("无法启动 amem 专用的 TB Worker")
            started = True
            yield submit
        finally:
            try:
                if started:
                    command("worker", "stop")
            finally:
                server.shutdown()
                thread.join()


@contextmanager
def tb_completion_pool(concurrency: int):
    """Yield a per-chunk adapter with its task timeout and bounded transient retry.

    Source-level checkpoints deliberately stay outside this adapter: a retry here
    can repeat only the current chunk, never an entire multi-chunk source.
    """
    with tb_task_pool(concurrency) as submit:
        def complete(instruction: str, data: object) -> dict:
            attempted = False

            def attempt():
                nonlocal attempted
                retry = attempted
                attempted = True
                return submit("amem 知识提炼", lambda: complete_json(instruction, data, retry=retry))

            return retry_transient(attempt)

        yield complete


def run_cleanup_tasks(submit, work: list[tuple[str, Callable]], concurrency: int = 3):
    """Keep collected records in memory and return only a receipt through TB."""
    def run_one(item):
        title, collect = item
        output = []

        def clean():
            output.append(collect())
            return {"cleaned": True}

        receipt = submit(title, clean)
        if receipt != {"cleaned": True} or len(output) != 1:
            raise ModelError(f"{title} 缺少可验收的清洗结果")
        return output[0]

    if len(work) < 2:
        return list(map(run_one, work))
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        return list(pool.map(run_one, work))
