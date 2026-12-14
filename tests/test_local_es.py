"""No live memory or Elasticsearch needed for these connector tests."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

from amem import cli, elastic, index_service, knowledge, local_es


class FakeResponse(io.BytesIO):
    status = 200

    def __init__(self, payload):
        super().__init__(json.dumps(payload, ensure_ascii=False).encode())


class PersistentLocalElasticTests(unittest.TestCase):
    key = "synthetic-test-key"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="amem-local-es-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        environment = patch.dict(os.environ, {"HOME": str(self.home)}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.repo = self.home / "agent-memory"
        self.repo.mkdir()
        self.config = self.home / ".local" / "share" / "amem-es" / "client.json"
        self.config.parent.mkdir(parents=True, mode=0o700)
        network = patch.object(elastic._OPENER, "open",
                               side_effect=AssertionError("unexpected network transport"))
        self.transport = network.start()
        self.addCleanup(network.stop)

    def write_profile(self, value=None, permissions=0o600):
        payload = {"url": local_es._ALLOWED_URL, "api_key": self.key} if value is None else value
        self.config.write_text(json.dumps(payload), encoding="utf-8")
        self.config.chmod(permissions)

    def seed(self):
        relative = "history/codex/valid.md"
        source = self.repo / relative
        source.parent.mkdir(parents=True)
        quote = "网关断线恢复沿用原游标。"
        source.write_text(f"# 有效证据\n\n{quote}\n", encoding="utf-8")
        with knowledge._index(self.repo) as db:
            db.execute(
                "INSERT INTO source(path,fingerprint,project,source_day,state) VALUES(?,?,?,?,?)",
                (relative, hashlib.sha256(source.read_bytes()).hexdigest(), "demo", "2026-12-14", "extracted"),
            )
            db.execute("INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
                       (relative, "断线恢复沿用原游标", "deploy", quote))
        return relative

    def test_only_default_vault_and_unset_url_use_private_profile(self):
        other = self.home / "other"
        other.mkdir()
        self.assertFalse(index_service.status(self.repo)["enabled"])
        self.write_profile()
        self.assertTrue(index_service.status(self.repo)["enabled"])
        self.assertFalse(index_service.status(other)["enabled"])
        with patch.dict(os.environ, {"AMEM_ES_URL": ""}), patch(
                "amem.local_es._credential", side_effect=AssertionError("private profile was read")):
            self.assertFalse(index_service.status(self.repo)["enabled"])
        with patch.dict(os.environ, {"AMEM_ES_URL": "http://127.0.0.1:9200",
                                     "AMEM_ES_API_KEY": "explicit-fixture-key"}), patch(
                "amem.local_es._credential", side_effect=AssertionError("private profile was read")):
            backend = local_es.for_repo(self.repo, elastic)
            self.assertIs(backend, elastic)
            self.assertTrue(index_service.status(other)["enabled"])
            client = backend._client()
            self.assertEqual(client.base_url, "http://127.0.0.1:9200")
            self.assertEqual(client._auth_headers()["Authorization"], "ApiKey explicit-fixture-key")
        self.transport.assert_not_called()

    def test_invalid_profiles_and_wrong_permissions_fail_closed(self):
        items = [
            {"url": "http://localhost:19200", "api_key": self.key},
            {"url": "http://127.0.0.1:19201", "api_key": self.key},
            {"url": local_es._ALLOWED_URL, "api_key": ""},
            {"url": local_es._ALLOWED_URL, "api_key": self.key + "\r\n"},
            {"url": local_es._ALLOWED_URL, "api_key": "x" * 8193},
            {"url": local_es._ALLOWED_URL, "api_key": 12},
            {"url": local_es._ALLOWED_URL, "api_key": self.key, "extra": "x" * 17000},
        ]
        for payload in items:
            with self.subTest(url=payload.get("url"), key_length=len(str(payload.get("api_key")))):
                self.write_profile(payload)
                with self.assertRaisesRegex(elastic.ElasticConfigError, "^invalid private local ES client configuration$"):
                    index_service.rebuild(self.repo)
                self.assertFalse(index_service.status(self.repo)["enabled"])
        self.write_profile(permissions=0o640)
        with self.assertRaises(elastic.ElasticConfigError):
            index_service.sync(self.repo)
        self.assertFalse((self.repo / ".amem").exists())
        self.transport.assert_not_called()

    def test_duplicate_attributes_hardlinks_and_malformed_json_are_rejected(self):
        self.write_profile()
        os.link(self.config, self.config.with_suffix(".copy"))
        with self.assertRaises(elastic.ElasticConfigError):
            local_es.for_repo(self.repo, elastic)
        self.config.with_suffix(".copy").unlink()
        for payload in (
            b'{"url":"http://127.0.0.1:19200","api_key":"first","api_key":"second"}',
            b'{"sample":"synthetic-test-key",',
        ):
            self.config.write_bytes(payload)
            with self.assertRaises(elastic.ElasticConfigError) as failure:
                local_es.for_repo(self.repo, elastic)
            self.assertNotIn(self.key, str(failure.exception))
        self.transport.assert_not_called()

    def test_symlink_file_and_directory_rejected(self):
        self.write_profile()
        path = self.config.with_name("substitute.json")
        self.config.rename(path)
        self.config.symlink_to(path)
        with self.assertRaises(elastic.ElasticConfigError):
            local_es.for_repo(self.repo, elastic)
        self.config.unlink()
        path.rename(self.config)
        dirname = self.config.parent.with_name("elsewhere")
        self.config.parent.rename(dirname)
        self.config.parent.symlink_to(dirname, target_is_directory=True)
        with self.assertRaises(elastic.ElasticConfigError):
            local_es.for_repo(self.repo, elastic)
        self.transport.assert_not_called()

    def test_status_cli_reports_only_vault_alias_without_connections_or_secrets(self):
        self.write_profile()
        args = [sys.executable, "-B", "-m", "amem", "index", "status", "--json"]
        value = subprocess.check_output(args, text=True, timeout=15)
        self.assertEqual(json.loads(value)["alias"], index_service._vault_alias(self.repo))
        self.assertNotIn(self.key, value)
        self.assertNotIn("127.0.0.1", value)
        env = dict(os.environ, AMEM_ES_URL="")
        disabled = json.loads(subprocess.check_output(args, text=True, timeout=15, env=env))
        self.assertFalse(disabled["enabled"])
        self.assertIsNone(disabled["alias"])

    def test_real_index_pipeline_uses_one_alias_and_authenticates_only_local_requests(self):
        self.write_profile()
        relative = self.seed()
        alias = index_service._vault_alias(self.repo)
        remote: dict = {}
        index: list[str] = []
        requests = []  # Intercepted URLs/methods, not credential data.

        def transport(request, *, timeout):
            self.assertEqual(request.get_header("Authorization"), "ApiKey " + self.key)
            self.assertEqual(timeout, elastic._TIMEOUT_SECONDS)
            parsed = urlsplit(request.full_url)
            self.assertEqual(parsed.netloc, "127.0.0.1:19200")
            route, method = parsed.path, request.get_method()
            requests.append((route, method))
            if route == "/_alias/" + alias:
                if not index:
                    raise HTTPError(request.full_url, 404, "missing", {}, io.BytesIO(b"{}"))
                return FakeResponse({index[0]: {"aliases": {alias: {}}}})
            if route == "/_aliases":
                actions = json.loads(request.data)["actions"]
                self.assertEqual(actions[-1]["add"]["alias"], alias)
                index.append(actions[-1]["add"]["index"])
            elif route.endswith("/_bulk"):
                for line in request.data.decode().splitlines()[1::2]:
                    item = json.loads(line)
                    remote[str(item["id"])] = item
                return FakeResponse({"errors": False, "items": [{"index": {"status": 200}}]})
            elif route.endswith("/_search"):
                prefix = route.split("/")[1]
                self.assertIn(prefix, {alias, index[0]})
                return FakeResponse({"hits": {"hits": [
                    {"_id": key, "_source": item} for key, item in remote.items()
                ]}})
            elif method == "PUT" or route.endswith("/_refresh"):
                self.assertTrue(route.startswith("/" + alias + "-"))
            else:
                self.fail(f"unexpected synthetic transport: {method} {route}")
            return FakeResponse({})

        self.transport.side_effect = transport
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["index", "rebuild", "--memory-repo", str(self.repo), "--json"]), 0)
        self.assertTrue(json.loads(out.getvalue())["remote_updated"])
        found = index_service.search_indexed(self.repo, "断线恢复", project="demo", limit=3)
        self.assertEqual([(item["source"], item["retrieval"]) for item in found], [(relative, "elasticsearch")])
        self.assertTrue(index_service.sync(self.repo)["remote_updated"])
        before = len(requests)
        self.assertEqual(index_service.status(self.repo)["alias"], alias)
        self.assertEqual(len(requests), before)  # status reports config, not liveness.
        with patch.dict(os.environ, {"AMEM_ES_URL": ""}):
            self.assertEqual(index_service.search_indexed(self.repo, "断线恢复"), [])
        self.assertEqual(len(requests), before)

    def test_runtime_errors_stay_local_without_exposing_credentials(self):
        self.write_profile()
        relative = self.seed()
        index_service._prepare_documents(self.repo, seal=True)
        def deny(request, **_):
            raise HTTPError(request.full_url, 401, self.key, {}, io.BytesIO(b"{}"))
        self.transport.side_effect = deny
        self.assertEqual(index_service.search_formal(self.repo, "断线恢复")[0]["source"], relative)
        with self.assertRaises(elastic.ElasticError) as failure:
            index_service.rebuild(self.repo)
        self.assertNotIn(self.key, str(failure.exception))
