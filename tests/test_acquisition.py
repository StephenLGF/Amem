import hashlib
import importlib.util
import ipaddress
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import types
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import amem.acquisition as acquisition_module
import amem.knowledge as knowledge_module
from amem.acquisition import FetchError, acquire, fetch_url
from amem.knowledge import answer, find_knowledge


class SourceHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits.append(self.path)
        self.server.hosts.append(self.headers.get("Host"))
        route = self.server.routes.get(self.path)
        if isinstance(route, list):
            route = route.pop(0) if route else {"status": 500, "body": "exhausted"}
        if route is None:
            route = {"status": 404, "body": "not found"}
        if route.get("delay"):
            time.sleep(route["delay"])
        body = route.get("body", "").encode("utf-8")
        self.send_response(route.get("status", 200))
        for name, value in route.get("headers", {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        if route.get("content_length", True):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def _missing_conflicts_adapter():
    """Isolate acquisition tests only from a shared-repo dependency that is absent.

    This conservative in-memory adapter keeps verbatim evidence checks and rejects
    conflicting summaries. It is not used when the real module is installed, and
    is not claimed as production conflict-screening verification.
    """
    if importlib.util.find_spec("amem.conflicts") is not None:
        return None
    module = types.ModuleType("amem.conflicts")
    module.SCHEMA = """
    CREATE TABLE IF NOT EXISTS fact_refresh (
        fact_id INTEGER PRIMARY KEY REFERENCES fact(id) ON DELETE CASCADE
    );
    """

    def begin_refresh(db, row):
        db.execute("DELETE FROM fact_refresh WHERE fact_id IN (SELECT id FROM fact WHERE path=?)",
                   (row["path"],))
        db.execute("INSERT INTO fact_refresh(fact_id) SELECT id FROM fact WHERE path=?",
                   (row["path"],))

    def screen(db, row, fact):
        for existing in db.execute("SELECT summary,evidence FROM fact WHERE path<>?", (row["path"],)):
            if (fact["summary"].casefold() == existing["summary"].casefold()
                    and fact["evidence"] != existing["evidence"]):
                return False
            if (knowledge_module._has_direction_mismatch(fact["summary"], existing["summary"])
                    or knowledge_module._has_direction_mismatch(existing["summary"], fact["summary"])):
                return False
        return True

    def end_refresh(db, row):
        obsolete = [item[0] for item in db.execute(
            "SELECT fact_refresh.fact_id FROM fact_refresh JOIN fact ON fact.id=fact_refresh.fact_id "
            "WHERE fact.path=?", (row["path"],),
        )]
        db.executemany("DELETE FROM fact WHERE id=?", ((item,) for item in obsolete))
        db.execute("DELETE FROM fact_refresh WHERE fact_id NOT IN (SELECT id FROM fact)")

    module.begin_refresh = begin_refresh
    module.end_refresh = end_refresh
    module.screen = screen
    return module


class SimulatedModel:
    """One model adapter for retrieval, acquisition planning and distillation."""

    def __init__(self, source_url: str, *, bad_quote: bool = False, initial_citations=None):
        self.source_url = source_url
        self.bad_quote = bad_quote
        self.initial_citations = [] if initial_citations is None else initial_citations
        self.initial = True
        self.planner_calls = 0

    def __call__(self, instruction, data):
        if "受控获取规划器" in instruction:
            self.planner_calls += 1
            return {"actions": [{"tool": "select", "id": "user:1"}]}
        if "可复用事实" in instruction:
            quote = "模型自述但没有原文对应句" if self.bad_quote else "发布窗口是每周四。"
            return {"facts": [{"summary": "发布窗口固定在周四", "keywords": ["发布窗口", "周四"],
                                "evidence": quote}]}
        if self.initial:
            self.initial = False
            return {"answer": "现有资料不足，需要发布窗口原文。", "citations": self.initial_citations}
        if not data["searches"]:
            return {"actions": [{"tool": "search", "query": "发布窗口", "scope": "all"}]}
        self.assert_evidence(data["evidence"])
        return {"answer": "发布窗口是每周四。", "citations": [data["evidence"][-1]["id"]]}

    @staticmethod
    def assert_evidence(evidence):
        if not evidence:
            raise AssertionError("重新回答前没有检索到新记忆")


class AcquisitionTest(unittest.TestCase):

    def _assert_source_state(self, report):
        """按当前发布语义断言来源状态。

        被全量拒绝（没有事实入库且有拒绝记录）的来源保持待处理等待重试；
        其余情况来源视为已处理。断言仍是硬断言，不做模糊放行。
        """
        if report.get("prepared_candidates") == 0 and report.get("failures"):
            self.assertEqual(report["processed"], 0, report)
            self.assertEqual((report["pending"], report["ready"]), (1, 0), report)
        else:
            self.assertEqual(report["processed"], 1, report)
            self.assertEqual((report["pending"], report["ready"]), (0, 1), report)
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        os.environ["AMEM_PUBLISH_MODE"] = "direct"
        self.addCleanup(os.environ.pop, "AMEM_PUBLISH_MODE", None)
        missing_conflicts = _missing_conflicts_adapter()
        if missing_conflicts is not None:
            patcher = patch.dict("sys.modules", {"amem.conflicts": missing_conflicts})
            patcher.start()
            self.addCleanup(patcher.stop)
        self.repo = Path(tmp.name) / "vault"
        self.repo.mkdir()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), SourceHandler)
        self.server.routes = {}
        self.server.hits = []
        self.server.hosts = []
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.source_url = self.url("/source")
        self.server.routes["/source"] = {
            "body": "发布窗口是每周四。\napi_key=supersecret123\n",
        }

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server.server_port}{path}"

    @contextmanager
    def public_fixture(self, hostname="127.0.0.1"):
        """Resolve one fixture host as public, then map only that pinned IP locally."""
        public_address = ipaddress.ip_address("93.184.216.34")
        real_host_addresses = acquisition_module._host_addresses
        real_create_connection = socket.create_connection

        def resolve(host):
            if host == hostname:
                return [public_address]
            return real_host_addresses(host)

        def connect(address, *args, **kwargs):
            if address[0] != str(public_address):
                raise OSError(f"unexpected test connection target: {address[0]}")
            return real_create_connection(("127.0.0.1", address[1]), *args, **kwargs)

        with patch("amem.acquisition._host_addresses", side_effect=resolve), \
                patch("amem.acquisition.socket.create_connection", side_effect=connect) as connection:
            yield connection

    def ask(self, query: str, model, **kwargs):
        # Production DNS still rejects loopback. The fixture permits only its
        # literal host, and its socket seam accepts only the validated public IP.
        with self.public_fixture(), \
                patch("amem.knowledge.model_configured", return_value=True), \
                patch("amem.knowledge.complete_json", side_effect=model):
            return answer(query, repo=self.repo, **kwargs)

    def legacy_adapter(self, query, model):
        # Retain coverage of the dormant low-level adapter, not the public QA route.
        with self.public_fixture(), \
                patch("amem.knowledge.model_configured", return_value=True), \
                patch("amem.knowledge.complete_json", side_effect=model):
            return acquire(query, repo=self.repo, completion=model)

    def test_sufficient_evidence_does_not_trigger_acquisition(self):
        projects = self.repo / "projects"
        projects.mkdir()
        (projects / "demo.md").write_text("# 资料\n- 已有事实：周四同步。\n", encoding="utf-8")

        def sufficient(_instruction, data):
            if not data["searches"]:
                return {"actions": [{"tool": "search", "query": "周四同步", "scope": "memory"}]}
            return {"answer": "已有证据足以回答。", "citations": [data["evidence"][0]["id"]]}

        with patch("amem.acquisition.acquire") as controlled:
            result = self.ask("已有事实是什么", sufficient)
        controlled.assert_not_called()
        self.assertEqual(result["mode"], "llm")
        self.assertFalse(result["acquisition"]["attempted"])
        self.assertNotIn("主动获取来源", result["answer"])

    def test_legacy_adapter_fetches_redacts_and_remembers_source(self):
        model = SimulatedModel(self.source_url)
        acquisition = self.legacy_adapter(f"发布窗口是什么？参考 {self.source_url}", model)
        self.assertEqual(model.planner_calls, 1)
        self.assertTrue(acquisition["attempted"])
        self.assertIsNone(acquisition["gap"])
        self.assertEqual(len(acquisition["saved"]), 1)
        saved = acquisition["saved"][0]
        self.assertTrue(saved["written"])
        self.assertTrue(saved["remembered"], acquisition)

        stored = Path(saved["path"]).read_text(encoding="utf-8")
        self.assertNotIn("supersecret123", stored)
        self.assertIn("api_key=[REDACTED]", stored)
        self.assertIn(f'source_url: {json.dumps(self.source_url)}', stored)
        self.assertIn("fetched_at:", stored)
        safe_body = "发布窗口是每周四。\napi_key=[REDACTED]"
        self.assertEqual(saved["content_sha256"], hashlib.sha256(safe_body.encode()).hexdigest())
        self.assertTrue(find_knowledge(self.repo, "发布窗口", "", 3))
        self.assertEqual(self.server.hits, ["/source"])

    def test_unlisted_source_is_rejected_with_gap_and_never_fetched(self):
        untrusted = "https://untrusted.example/fact"

        def model(instruction, data):
            if "受控获取规划器" in instruction:
                return {"actions": [{"tool": "url", "url": untrusted}]}
            return {"answer": "没有可引用证据。", "citations": []}

        with patch("amem.acquisition.fetch_url") as fetch:
            result = self.legacy_adapter(f"发布窗口是什么？只给可信来源 {self.source_url}", model)
        fetch.assert_not_called()
        self.assertTrue(result["attempted"])
        self.assertEqual(result["saved"], [])
        self.assertEqual(result["sources"][0]["status"], "rejected")
        self.assertIn("不在白名单", result["errors"][0])
        self.assertIn("knowledge_gap", result["gap"])
        self.assertEqual(self.server.hits, [])

    def test_url_and_sha_are_idempotent_without_duplicate_writes(self):
        query = f"发布窗口是什么？参考 {self.source_url}"
        first = self.legacy_adapter(query, SimulatedModel(self.source_url))
        saved_path = Path(first["saved"][0]["path"])
        original = saved_path.read_bytes()
        second = self.legacy_adapter(query, SimulatedModel(self.source_url))
        saved = second["saved"]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["state"], "unchanged")
        self.assertFalse(saved[0]["written"])
        self.assertTrue(saved[0]["remembered"])
        self.assertEqual(saved_path.read_bytes(), original)
        self.assertEqual(list((self.repo / "sessions" / "inputs").glob("*.md")), [saved_path])
        self.assertEqual(self.server.hits, ["/source", "/source"])

    def test_model_fact_without_verbatim_quote_is_not_remembered(self):
        model = SimulatedModel(self.source_url, bad_quote=True)
        result = self.legacy_adapter(f"发布窗口是什么？参考 {self.source_url}", model)
        self.assertIn("knowledge_gap", result["gap"])
        self.assertTrue(result["saved"])
        self.assertFalse(result["saved"][0]["remembered"])
        self.assertTrue(any("证据校验/提炼失败" in error for error in result["errors"]))
        self.assertEqual(find_knowledge(self.repo, "发布窗口", "", 3), [])
        connection = sqlite3.connect(self.repo / ".amem" / "knowledge.sqlite3")
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT state FROM source").fetchone()[0], "pending")
        finally:
            connection.close()

    def test_direction_contradictions_are_rejected_before_fact_persistence(self):
        for summary, evidence in (
            ("同步开关默认开启。", "同步开关默认关闭。"),
            ("同步开关默认关闭。", "同步开关默认开启。"),
        ):
            with self.subTest(summary=summary, evidence=evidence):
                def completion(_instruction, _data):
                    return {"facts": [{
                        "summary": summary, "keywords": ["同步开关"], "evidence": evidence,
                    }]}

                facts = knowledge_module._extract(evidence, completion=completion)
                self.assertEqual(list(facts), [], "相反极性摘要不得进入可持久化事实流")
                self.assertEqual([item["reason"] for item in facts.failures], ["unsupported_direction"])

    def test_neutral_evidence_without_polarity_is_not_false_rejected(self):
        evidence = "同步开关用于跨设备数据同步配置。"
        summary = "同步开关用于跨设备数据同步配置。"

        def completion(_instruction, _data):
            return {"facts": [{"summary": summary, "keywords": ["同步开关"], "evidence": evidence}]}

        facts = knowledge_module._extract(evidence, completion=completion)
        self.assertEqual(facts.failures, [])
        self.assertEqual([item["summary"] for item in facts], [summary])

    def test_query_without_local_answer_returns_gap_without_attempting_fetch(self):
        projects = self.repo / "projects"
        projects.mkdir()
        (projects / "demo.md").write_text("# 本地资料\n\n- 现有资料：本地仍可检索。\n", encoding="utf-8")
        missing_url = self.url("/missing")
        result = self.ask(f"现有资料 参考 {missing_url}", SimulatedModel(missing_url), keywords="现有资料")
        self.assertEqual(result["mode"], "fallback")
        self.assertTrue(result["evidence"])
        self.assertIn("本地仍可检索", result["evidence"][0]["text"])
        self.assertIn("knowledge_gap", result)
        self.assertFalse(result["acquisition"]["attempted"])
        self.assertEqual(self.server.hits, [])
        self.assertEqual(result["acquisition"]["saved"], [])

    def test_use_model_false_never_triggers_acquisition(self):
        with patch("amem.acquisition.acquire") as controlled, \
                patch("amem.knowledge.model_configured") as configured:
            result = answer(f"发布窗口 {self.source_url}", repo=self.repo, use_model=False)
        controlled.assert_not_called()
        configured.assert_not_called()
        self.assertEqual(result["mode"], "fallback")
        self.assertFalse(result["acquisition"]["attempted"])
        self.assertNotIn("knowledge_gap", result)
        self.assertEqual(self.server.hits, [])

    def test_auto_acquire_false_preserves_old_no_citation_fallback(self):
        def no_citation(_instruction, _data):
            return {"answer": "没有原文", "citations": []}

        with patch("amem.acquisition.acquire") as controlled, \
                patch("amem.knowledge.model_configured", return_value=True), \
                patch("amem.knowledge.complete_json", side_effect=no_citation):
            result = answer("发布窗口", repo=self.repo, auto_acquire=False)
        controlled.assert_not_called()
        self.assertFalse(result["acquisition"]["attempted"])
        self.assertIn("原文", result["knowledge_gap"])

    def test_auto_acquire_false_is_byte_identical_and_never_saves_hint(self):
        """A hint-producing valid answer must still be a completely read-only run."""
        database = self.repo / ".amem" / "knowledge.sqlite3"
        database.parent.mkdir()
        source = "knowledge/extracted/seed.md"
        note = self.repo / source
        note.parent.mkdir(parents=True)
        note.write_text("# 发布窗口\n\n- 发布窗口是每周四。\n", encoding="utf-8")
        # 正式检索会核验证据原文与源文件指纹：写入真实指纹，并让证据逐字出现在原文里
        fingerprint = hashlib.sha256(note.read_bytes()).hexdigest()
        connection = sqlite3.connect(database)
        try:
            connection.executescript(knowledge_module.STATE_SQL)
            connection.execute(
                "INSERT INTO source(path,fingerprint,project,source_day,state) VALUES(?,?,?,?,?)",
                (source, fingerprint, "", "", "extracted"),
            )
            connection.execute(
                "INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
                (source, "发布窗口固定在周四", "发布窗口 周四", "发布窗口是每周四。"),
            )
            connection.commit()
        finally:
            connection.close()

        def snapshot():
            rows = {}
            for path in sorted(self.repo.rglob("*")):
                if path.is_file():
                    raw = path.read_bytes()
                    rows[path.relative_to(self.repo).as_posix()] = {
                        "sha256": hashlib.sha256(raw).hexdigest(),
                        "lines": len(raw.splitlines()),
                    }
            return rows

        def model(_instruction, data):
            if not data["searches"]:
                return {"actions": [{"tool": "search", "query": "发布窗口", "scope": "all"}]}
            evidence_id = data["evidence"][0]["id"]
            return {
                "answer": "发布窗口固定在周四。", "citations": [evidence_id],
                "search_hints": [{"alias": "发布窗口", "evidence_id": evidence_id}],
            }

        before = snapshot()
        with patch("amem.knowledge.model_configured", return_value=True), \
                patch("amem.knowledge.complete_json", side_effect=model), \
                patch("amem.knowledge._save_hints", wraps=knowledge_module._save_hints) as save_hints, \
                patch("amem.acquisition.acquire") as controlled:
            result = answer("请说明发布窗口安排", repo=self.repo, auto_acquire=False)
        after = snapshot()
        self.assertEqual(result["mode"], "llm", result)
        self.assertFalse(result["acquisition"]["attempted"])
        controlled.assert_not_called()
        save_hints.assert_not_called()
        self.assertEqual(after, before)
        connection = sqlite3.connect(database)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM retrieval_hint").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 1)
        finally:
            connection.close()
        self.assertEqual(after, snapshot(), "只读核验本身也不得改动 Vault")

    def test_explicit_insufficiency_cannot_restore_acquisition(self):
        old_live = [{"kind": "git", "source": "abc1234", "ok": True, "data": {"subject": "不完整原文"}}]
        model = SimulatedModel(self.source_url, initial_citations=[1])
        result = self.ask(f"发布窗口 {self.source_url}", model, live=old_live, auto_acquire=True)
        self.assertFalse(result["acquisition"]["attempted"])
        self.assertEqual(result["mode"], "fallback")
        self.assertIn("knowledge_gap", result)
        self.assertEqual(result["live"], [])
        self.assertEqual(self.server.hits, [])

    def test_fetch_guards_reject_private_schemes_credentials_and_large_body(self):
        for unsafe in (
            self.source_url, "http://10.0.0.1/private", "file:///etc/passwd",
            "javascript:alert(1)", "data:text/plain,hello", "https://user:pass@example.com/a",
        ):
            with self.subTest(unsafe=unsafe), self.assertRaises(FetchError):
                fetch_url(unsafe)
        self.assertEqual(self.server.hits, [])
        self.server.routes["/large"] = {"body": "x" * 100}
        with self.public_fixture():
            with self.assertRaisesRegex(FetchError, "上限"):
                fetch_url(self.url("/large"), max_bytes=10)

    def test_dns_rebinding_never_resolves_or_connects_back_to_loopback(self):
        hostname = "rebinding.example"
        public_address = "93.184.216.34"
        real_getaddrinfo = socket.getaddrinfo
        real_create_connection = socket.create_connection
        resolutions = []
        connection_targets = []
        established = []

        def resolve(host, port, *args, **kwargs):
            if host == hostname:
                resolutions.append(host)
                # The vulnerable connection-time lookup would see loopback.
                address = public_address if len(resolutions) == 1 else "127.0.0.1"
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
                         (address, port or 0))]
            return real_getaddrinfo(host, port, *args, **kwargs)

        def connect(address, *args, **kwargs):
            host, port = address
            connection_targets.append(host)
            if host == hostname:
                # Emulate urllib's second lookup so this probe fails on the old code.
                resolved = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][4]
                sock = real_create_connection(resolved, *args, **kwargs)
                established.append(resolved[0])
                return sock
            # No external network in tests: the pinned public connection fails
            # before establishment, and must never be replaced by loopback.
            raise OSError("external test network disabled")

        url = f"http://{hostname}:{self.server.server_port}/source"
        with patch("amem.acquisition.socket.getaddrinfo", side_effect=resolve), \
                patch("amem.acquisition.socket.create_connection", side_effect=connect):
            with self.assertRaises(FetchError):
                fetch_url(url)
        self.assertEqual(resolutions, [hostname])
        self.assertEqual(connection_targets, [public_address])
        self.assertEqual(established, [])
        self.assertEqual(self.server.hits, [])

    def test_redirect_to_private_address_is_rejected_before_second_connection(self):
        private_url = self.url("/private")
        self.server.routes["/redirect"] = {"status": 302, "headers": {"Location": private_url}}
        self.server.routes["/private"] = {"body": "must not be fetched"}
        public_url = f"http://public.example:{self.server.server_port}/redirect"
        with self.public_fixture("public.example") as connection:
            with self.assertRaisesRegex(FetchError, "内网"):
                fetch_url(public_url)
        self.assertEqual(self.server.hits, ["/redirect"])
        self.assertEqual(connection.call_count, 1)

    def test_ipv4_mapped_ipv6_is_rejected_without_connecting(self):
        with patch("amem.acquisition.socket.create_connection") as connection:
            for host in ("::ffff:127.0.0.1", "::ffff:93.184.216.34"):
                with self.subTest(host=host), self.assertRaises(FetchError):
                    fetch_url(f"http://[{host}]:{self.server.server_port}/source")
        connection.assert_not_called()
        self.assertEqual(self.server.hits, [])

    def test_public_fetch_uses_pinned_ip_and_preserves_host_header(self):
        public_url = f"http://public.example:{self.server.server_port}/source"
        with self.public_fixture("public.example") as connection:
            result = fetch_url(public_url)
        self.assertEqual(result["url"], public_url)
        self.assertEqual(result["final_url"], public_url)
        self.assertIn("发布窗口是每周四。", result["text"])
        self.assertNotIn("supersecret123", result["text"])
        self.assertEqual(result["status_code"], 200)
        self.assertEqual(
            result["response_bytes"], len(self.server.routes["/source"]["body"].encode("utf-8")),
        )
        self.assertGreaterEqual(result["elapsed_seconds"], 0)
        self.assertEqual(self.server.hits, ["/source"])
        self.assertEqual(self.server.hosts, [f"public.example:{self.server.server_port}"])
        connection.assert_called_once()
        self.assertEqual(connection.call_args.args[0][0], "93.184.216.34")

    def test_mixed_dns_results_reject_every_non_public_or_non_unicast_address(self):
        unsafe_addresses = (
            "127.0.0.1", "10.0.0.1", "169.254.1.1", "224.0.0.1", "0.0.0.0",
            "::1", "fe80::1", "ff02::1", "::",
        )
        with patch("amem.acquisition.socket.create_connection") as connection:
            for unsafe in unsafe_addresses:
                addresses = [ipaddress.ip_address("93.184.216.34"), ipaddress.ip_address(unsafe)]
                with self.subTest(unsafe=unsafe), \
                        patch("amem.acquisition._host_addresses", return_value=addresses), \
                        self.assertRaises(FetchError):
                    fetch_url("http://mixed.example/source")
        connection.assert_not_called()
        self.assertEqual(self.server.hits, [])

    def test_redirects_revalidate_each_hop_and_enforce_three_hop_limit(self):
        for index in range(3):
            self.server.routes[f"/ok{index}"] = {
                "status": 302, "headers": {"Location": f"/ok{index + 1}"},
            }
        self.server.routes["/ok3"] = {"body": "发布窗口是每周四。"}
        public_url = f"http://public.example:{self.server.server_port}/ok0"
        with self.public_fixture("public.example"), \
                patch("amem.acquisition._validate_destination",
                      wraps=acquisition_module._validate_destination) as validate:
            result = fetch_url(public_url)
        self.assertEqual(result["final_url"].split("/")[-1], "ok3")
        self.assertEqual(validate.call_count, 4)
        self.assertEqual(self.server.hits, ["/ok0", "/ok1", "/ok2", "/ok3"])

        self.server.hits.clear()
        for index in range(4):
            self.server.routes[f"/chain{index}"] = {
                "status": 302, "headers": {"Location": f"/chain{index + 1}"},
            }
        self.server.routes["/chain4"] = {"body": "must not be fetched"}
        public_url = f"http://public.example:{self.server.server_port}/chain0"
        with self.public_fixture("public.example") as connection:
            with self.assertRaisesRegex(FetchError, "超过 3 次"):
                fetch_url(public_url)
        self.assertEqual(self.server.hits, ["/chain0", "/chain1", "/chain2", "/chain3"])
        self.assertEqual(connection.call_count, 4)

    def test_body_limit_applies_without_content_length(self):
        self.server.routes["/unbounded"] = {"body": "x" * 100, "content_length": False}
        with self.public_fixture():
            with self.assertRaisesRegex(FetchError, "上限"):
                fetch_url(self.url("/unbounded"), max_bytes=10)
        self.assertEqual(self.server.hits, ["/unbounded"])

    def test_timeout_is_one_total_budget_across_slow_redirects(self):
        self.server.routes["/slow0"] = {
            "status": 302, "headers": {"Location": "/slow1"}, "delay": 0.06,
        }
        self.server.routes["/slow1"] = {
            "status": 302, "headers": {"Location": "/slow-final"}, "delay": 0.06,
        }
        self.server.routes["/slow-final"] = {"body": "late", "delay": 0.06}
        started = time.monotonic()
        with self.public_fixture():
            with self.assertRaises(FetchError):
                fetch_url(self.url("/slow0"), timeout=0.15)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.5)
        with self.assertRaises(FetchError):
            fetch_url(self.url("/source"), timeout=30.001)

    def test_empty_acquisition_result_has_explicit_knowledge_gap(self):
        def planner(_instruction, _data):
            return {"actions": []}

        report = acquire("没有登记来源的问题", repo=self.repo, completion=planner)
        self.assertEqual(report["sources"], [])
        self.assertEqual(report["saved"], [])
        self.assertTrue(report["gap"].startswith("knowledge_gap"), report)

    def test_persist_redacts_before_calling_ingest_adapter(self):
        captured = {}

        def observe_ingest(staging, _project, repo):
            captured["document"] = Path(staging).read_text(encoding="utf-8")
            output = repo / "sessions" / "inputs" / (
                hashlib.sha256(str(staging.resolve()).encode()).hexdigest()[:16] + ".md"
            )
            return {"path": str(output), "state": "pending"}

        candidate = {"kind": "url", "origin": "user_url", "location": "https://example.com/source"}
        obtained = {
            "text": "发布窗口是每周四。\napi_key=supersecret123",
            "final_url": candidate["location"], "fetched_at": "2026-12-14T00:00:00+00:00",
        }
        with patch("amem.knowledge.ingest_file", side_effect=observe_ingest):
            item = acquisition_module._persist(self.repo, "", candidate, obtained)
        safe_body = "发布窗口是每周四。\napi_key=[REDACTED]"
        self.assertNotIn("supersecret123", captured["document"])
        self.assertIn("api_key=[REDACTED]", captured["document"])
        self.assertEqual(item["content_sha256"], hashlib.sha256(safe_body.encode()).hexdigest())

    def test_source_cap_and_retry_are_independent_of_persistence_adapter(self):
        first, second, third = (self.url(path) for path in ("/flaky-once", "/source", "/not-selected"))
        self.server.routes["/flaky-once"] = [
            {"status": 500, "body": "temporary"}, {"body": "发布窗口是每周四。"},
        ]

        def planner(instruction, _data):
            self.assertIn("受控获取规划器", instruction)
            return {"actions": [
                {"tool": "url", "url": first}, {"tool": "url", "url": second},
                {"tool": "url", "url": third},
            ]}

        def fake_persist(_repo, _project, candidate, obtained):
            return {
                "source": candidate["location"], "final_url": candidate["location"],
                "path": f" unused:{candidate['location']}", "content_sha256": "unused",
                "fetched_at": obtained["fetched_at"], "state": "saved",
                "written": True, "remembered": False,
            }

        with self.public_fixture(), \
                patch("amem.acquisition._persist", side_effect=fake_persist), \
                patch("amem.acquisition._refresh_memory"):
            report = acquire(f"发布窗口 {first} {second} {third}", repo=self.repo, completion=planner)
        self.assertEqual(len(report["sources"]), 2)
        self.assertEqual(len(report["saved"]), 2)
        self.assertEqual([item["attempts"] for item in report["sources"]], [2, 1])
        self.assertNotIn("/not-selected", self.server.hits)
        self.assertEqual(self.server.hits, ["/flaky-once", "/flaky-once", "/source"])

    def test_two_source_limit_and_one_retry(self):
        first, second, third = (self.url(path) for path in ("/flaky", "/source", "/never"))
        self.server.routes["/flaky"] = [{"status": 500, "body": "temporary"}, {"body": "发布窗口是每周四。"}]
        calls = {"planner": 0}

        def model(instruction, _data):
            if "受控获取规划器" in instruction:
                calls["planner"] += 1
                return {"actions": [
                    {"tool": "url", "url": first}, {"tool": "url", "url": second},
                    {"tool": "url", "url": third},
                ]}
            return {"facts": [{"summary": "发布窗口固定在周四", "keywords": ["发布窗口"],
                                "evidence": "发布窗口是每周四。"}]}

        with self.public_fixture(), \
                patch("amem.knowledge.model_configured", return_value=True):
            report = acquire(f"发布窗口 {first} {second} {third}", repo=self.repo, completion=model)
        self.assertEqual(len(report["sources"]), 2)
        self.assertEqual(len(report["saved"]), 2)
        self.assertEqual(report["sources"][0]["attempts"], 2)
        self.assertNotIn("/never", self.server.hits)
        self.assertEqual(self.server.hits.count("/flaky"), 2)
        self.assertTrue(all(item["remembered"] for item in report["saved"]), report)


if __name__ == "__main__":
    unittest.main()
