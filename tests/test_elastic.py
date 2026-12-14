import copy
import json
import os
import re
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, unquote, urlsplit

from amem import elastic


class FakeElasticsearchHandler(BaseHTTPRequestHandler):
    """Small ES 8 REST test double, bound only to an ephemeral loopback port."""

    def log_message(self, *_args):
        pass

    def do_GET(self):
        self._dispatch("GET")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _respond(self, status=200, value=None):
        payload = b"" if value is None else json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status):
        self._respond(status, {"error": {"type": "test_error"}, "status": status})

    def _resolve(self, value):
        server = self.server
        if value in server.indices:
            return value
        indices = list(server.aliases.get(value, ()))
        if len(indices) == 1:
            return indices[0]
        return None

    @staticmethod
    def _tokens(text):
        return re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]", text.casefold())

    def _search(self, index, body):
        documents = list(self.server.indices[index].items())
        query = body["query"]
        clause = query.get("bool", {})
        for condition in clause.get("filter", []):
            field, expected = next(iter(condition["term"].items()))
            if field == "project":
                documents = [item for item in documents if item[1].get("project") == expected]
            elif field == "tags.raw":
                documents = [item for item in documents if expected in item[1].get("tags", [])]
        is_match_all = any("match_all" in item for item in clause.get("must", []))
        text = ""
        if clause.get("must") and "multi_match" in clause["must"][0]:
            text = clause["must"][0]["multi_match"]["query"]
        scored = []
        for ident, source in documents:
            summary = source.get("summary", "")
            quote = source.get("quote", "")
            haystack = " ".join(str(source.get(key, "")) for key in (
                "summary", "quote", "path", "project", "id", "dimension", "knowledge_id",
            )) + " " + " ".join(source.get("tags", []))
            folded = haystack.casefold()
            if text and not is_match_all:
                tokens = self._tokens(text)
                if not all(token in folded for token in tokens):
                    continue
                score = 10 * sum(token in summary.casefold() for token in tokens)
                score += 5 * sum(token in quote.casefold() for token in tokens)
                score += sum(token in folded for token in tokens)
                if text.casefold() in summary.casefold():
                    score += 40
                if text.casefold() in quote.casefold():
                    score += 20
                if text == ident or text == source.get("id"):
                    score += 100
            else:
                score = 1
            scored.append((score, str(ident), source, ident))
        scored.sort(key=lambda item: (-item[0], item[1]))
        size = body.get("size", 10)
        return [
            {"_id": ident, "_score": score, "_source": copy.deepcopy(source)}
            for score, _, source, ident in scored[:size]
        ]

    def _dispatch(self, method):
        server = self.server
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)
        if getattr(server, "auth_expected", None) is not None:
            server.auth_matched = self.headers.get("Authorization") == server.auth_expected
            if not server.auth_matched:
                self._error(401)
                return
        server.requests.append({"method": method, "path": path, "query": query, "raw": raw})
        if path == "/followed":
            server.redirect_followed = True
            self._respond(200, {"hits": {"hits": []}})
            return
        if server.redirect_next:
            server.redirect_next = False
            port = server.server_port
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{port}/followed")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            body = json.loads(raw) if raw and path.rsplit("/", 1)[-1] != "_bulk" else None
            if method == "GET" and path.startswith("/_alias/"):
                alias = path.removeprefix("/_alias/")
                indices = server.aliases.get(alias)
                if not indices:
                    self._error(404)
                else:
                    self._respond(value={index: {"aliases": {alias: {}}} for index in sorted(indices)})
                return
            if method == "PUT" and path.count("/") == 1:
                index = path[1:]
                if index in server.indices:
                    self._error(400)
                else:
                    server.indices[index] = {}
                    self._respond(value={"acknowledged": True, "index": index})
                return
            if method == "DELETE" and path.count("/") == 1:
                index = path[1:]
                if index not in server.indices:
                    self._error(404)
                else:
                    del server.indices[index]
                    for indices in server.aliases.values():
                        indices.discard(index)
                    self._respond(value={"acknowledged": True})
                return
            if method == "POST" and path == "/_aliases":
                if server.fail_aliases_once:
                    server.fail_aliases_once = False
                    self._error(500)
                    return
                # Validate the entire action list before changing any alias.
                for action in body["actions"]:
                    value = next(iter(action.values()))
                    if value["index"] not in server.indices:
                        self._error(400)
                        return
                for action in body["actions"]:
                    operation, value = next(iter(action.items()))
                    aliases = server.aliases.setdefault(value["alias"], set())
                    if operation == "add":
                        aliases.add(value["index"])
                    else:
                        aliases.discard(value["index"])
                if server.disconnect_after_alias_once:
                    server.disconnect_after_alias_once = False
                    self.close_connection = True
                    self.connection.close()
                    return
                self._respond(value={"acknowledged": True})
                return
            if method == "POST" and path.endswith("/_bulk"):
                index = path[1:].removesuffix("/_bulk")
                if index not in server.indices:
                    self._error(404)
                    return
                if server.fail_bulk_once:
                    server.fail_bulk_once = False
                    self._error(503)
                    return
                lines = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
                items = []
                errors = False
                cursor = 0
                while cursor < len(lines):
                    operation, metadata = next(iter(lines[cursor].items()))
                    cursor += 1
                    ident = metadata["_id"]
                    source = None
                    if operation != "delete":
                        source = lines[cursor]
                        cursor += 1
                    if server.fail_bulk_item_once == ident:
                        server.fail_bulk_item_once = None
                        status = 500
                        errors = True
                    elif operation == "index":
                        server.indices[index][ident] = copy.deepcopy(source)
                        status = 200
                    elif operation == "delete" and ident in server.indices[index]:
                        del server.indices[index][ident]
                        status = 200
                    else:
                        status = 404
                        errors = True
                    items.append({operation: {"_id": ident, "status": status}})
                self._respond(value={"errors": errors, "items": items})
                return
            if method == "POST" and path.endswith("/_refresh"):
                if raw:
                    self._error(400)
                    return
                self._respond(value={"_shards": {"failed": 0}})
                return
            if method == "DELETE" and path == "/_search/scroll":
                for scroll_id in body.get("scroll_id", []):
                    server.scrolls.pop(scroll_id, None)
                self._respond(value={"succeeded": True})
                return
            if method == "POST" and path == "/_search/scroll":
                scroll_id = body["scroll_id"]
                remaining = server.scrolls.get(scroll_id, [])
                size = server.scroll_sizes.get(scroll_id, 500)
                hits, remaining = remaining[:size], remaining[size:]
                if remaining:
                    server.scrolls[scroll_id] = remaining
                else:
                    server.scrolls.pop(scroll_id, None)
                    server.scroll_sizes.pop(scroll_id, None)
                self._respond(value={"_scroll_id": scroll_id, "hits": {"hits": hits}})
                return
            if method == "POST" and path.endswith("/_search"):
                if server.fail_search_once:
                    server.fail_search_once = False
                    self._error(503)
                    return
                index = self._resolve(path[1:].removesuffix("/_search"))
                if index is None:
                    self._error(404)
                    return
                scroll = "scroll" in query
                search_body = {**body, "size": len(server.indices[index])} if scroll else body
                hits = self._search(index, search_body)
                if scroll:
                    size = body["size"]
                    scroll_id = f"scroll-{len(server.scrolls) + 1}"
                    server.scroll_sizes[scroll_id] = size
                    if len(hits) > size:
                        server.scrolls[scroll_id] = hits[size:]
                        hits = hits[:size]
                    self._respond(value={"_scroll_id": scroll_id, "hits": {"hits": hits}})
                else:
                    self._respond(value={"hits": {"hits": hits}})
                return
            self._error(404)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            self._respond(400, {"error": {"type": "bad_test_request", "reason": str(exc)}})


class ElasticTest(unittest.TestCase):

    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeElasticsearchHandler)
        self.server.indices = {}
        self.server.aliases = {}
        self.server.requests = []
        self.server.scrolls = {}
        self.server.scroll_sizes = {}
        self.server.fail_aliases_once = False
        self.server.disconnect_after_alias_once = False
        self.server.fail_bulk_once = False
        self.server.fail_bulk_item_once = None
        self.server.fail_search_once = False
        self.server.redirect_next = False
        self.server.redirect_followed = False
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        environment = patch.dict(os.environ, {"AMEM_ES_URL": self.url})
        environment.start()
        self.addCleanup(environment.stop)

    @staticmethod
    def documents():
        return [
            {
                "id": "one", "path": "history/demo/one.md", "project": "alpha",
                "summary": "目录迁移使用 ElasticSearch_Client", "tags": ["部署", "v2"],
                "quote": "迁移时保留游标 DEMO-42。", "dimension": "ops", "version": 1,
                "fingerprint": "abc123", "start": 3, "end": 9, "knowledge_id": "fact-1",
            },
            {
                "id": "two", "path": "history/demo/two.md", "project": "alpha",
                "summary": "测试计划会刷新详情", "tags": ["部署", "v1"],
                "quote": "DEMO-42 的测试计划详情已经刷新。", "version": "2",
            },
            {
                "id": "three", "path": "history/other/three.md", "project": "beta",
                "summary": "目录迁移沿用旧空间", "tags": ["部署"],
                "quote": "另一项目的目录迁移说明。",
            },
        ]

    def all_documents(self):
        return sorted(elastic.search("", limit=20), key=lambda item: str(item["id"]))

    def test_disabled_and_loopback_configuration(self):
        with patch.dict(os.environ, {"AMEM_ES_URL": ""}):
            self.assertFalse(elastic.enabled())
            with self.assertRaises(elastic.ElasticDisabledError):
                elastic.search("anything")
        for value in (
            "http://example.com:9200", "http://192.168.1.2:9200", "http://localhost.example.com",
            "ftp://localhost:9200", "http://user@localhost:9200", "http://localhost:99999",
            "http://localhost:9200/?next=http://example.com", "not a URL",
        ):
            with self.subTest(value=value), patch.dict(os.environ, {"AMEM_ES_URL": value}):
                with self.assertRaises(elastic.ElasticConfigError):
                    elastic.enabled()
        for value in ("http://localhost:9200", "http://127.0.0.1:9200", "http://[::1]:9200"):
            with self.subTest(value=value), patch.dict(os.environ, {"AMEM_ES_URL": value}):
                self.assertTrue(elastic.enabled())

    def test_rebuild_search_filters_chinese_identifiers_and_relevance(self):
        documents = self.documents()
        report = elastic.rebuild(iter(documents))
        self.assertEqual((report["count"], report["indexed"]), (3, 3))
        self.assertEqual(len(self.server.indices), 1)
        self.assertEqual(elastic.search("one"), [documents[0]])
        self.assertEqual(
            {item["id"] for item in elastic.search("目录迁移")},
            {"one", "three"},
        )
        self.assertEqual(
            {item["id"] for item in elastic.search("DEMO-42")},
            {"one", "two"},
        )
        self.assertEqual([item["id"] for item in elastic.search("ElasticSearch_Client")], ["one"])
        self.assertEqual([item["id"] for item in elastic.search("目录迁移", project="alpha")], ["one"])
        self.assertEqual(
            [item["id"] for item in elastic.search("", tags=("部署", "v2"))],
            ["one"],
        )
        self.assertEqual(elastic.search("迁移", tags=("v2",)), [documents[0]])
        exact_id = {key: documents[0][key] for key in ("id", "path", "fingerprint")}
        self.assertEqual(elastic.search("迁移", tags=("v2",), identities_only=True), [exact_id])
        self.assertEqual(len(elastic.search("DEMO-42", limit=1)), 1)
        self.assertEqual(elastic.search("不存在的词"), [])
        search_request = next(
            request["raw"] for request in reversed(self.server.requests)
            if request["path"].endswith("/_search") and b'"tags.raw"' in request["raw"]
            and b'"multi_match"' in request["raw"]
        )
        payload = json.loads(search_request)
        clause = payload["query"]["bool"]
        self.assertEqual(clause["must"][0]["multi_match"]["operator"], "and")
        self.assertEqual(len(clause["filter"]), 1)  # The last search has one AND tag.

        previous_index = report["index"]
        replacement = elastic.rebuild([documents[1]])
        self.assertNotEqual(replacement["index"], previous_index)
        self.assertEqual(self.server.aliases[elastic._ALIAS], {replacement["index"]})
        self.assertEqual(set(self.server.indices), {replacement["index"]})
        self.assertEqual(elastic.search("DEMO-42"), [documents[1]])
        alias_request = next(
            request["raw"] for request in reversed(self.server.requests)
            if request["path"] == "/_aliases"
        )
        self.assertEqual(
            {next(iter(action)) for action in json.loads(alias_request)["actions"]},
            {"remove", "add"},
        )

    def test_rebuild_verifies_applied_alias_after_connection_loss(self):
        original = self.documents()[:1]
        old = elastic.rebuild(original)["index"]
        self.server.disconnect_after_alias_once = True
        report = elastic.rebuild(self.documents()[1:2])
        self.assertNotEqual(report["index"], old)
        self.assertEqual(self.server.aliases[elastic._ALIAS], {report["index"]})
        self.assertEqual(set(self.server.indices), {report["index"]})
        self.assertEqual(elastic.search("DEMO-42"), [self.documents()[1]])

    def test_rebuild_validation_or_bulk_failure_preserves_old_alias(self):
        original = self.documents()[:2]
        elastic.rebuild(original)
        old_index = next(iter(self.server.aliases[elastic._ALIAS]))
        old_documents = copy.deepcopy(self.server.indices[old_index])
        invalid_documents = [
            {"id": "bad", "content": "whole conversations must never be transmitted"},
            {"id": "bad", "tags": "not-a-list"},
            {"id": "duplicate"}, {"id": "duplicate"},
        ]
        cases = [
            [invalid_documents[0]],
            [invalid_documents[1]],
            invalid_documents[2:],
            [{"path": "missing-id"}],
            [{"id": "long-summary", "summary": "全" * 601}],
            [{"id": "full-text", "quote": "整段原文" * 226}],
        ]
        for documents in cases:
            with self.subTest(documents=documents):
                before = len(self.server.requests)
                with self.assertRaises((TypeError, ValueError)):
                    elastic.rebuild(documents)
                # Validation is completed before even reading alias state.
                self.assertEqual(len(self.server.requests), before)
                self.assertEqual(self.server.aliases[elastic._ALIAS], {old_index})
        self.server.fail_bulk_once = True
        with self.assertRaises(elastic.ElasticError):
            elastic.rebuild([{"id": "new", "summary": "不能切换的新索引"}])
        self.assertEqual(self.server.aliases[elastic._ALIAS], {old_index})
        self.assertEqual(set(self.server.indices), {old_index})
        self.assertEqual(self.server.indices[old_index], old_documents)
        self.server.fail_aliases_once = True
        with self.assertRaises(elastic.ElasticError):
            elastic.rebuild([{"id": "new", "summary": "别名失败也不能切换"}])
        self.assertEqual(self.server.aliases[elastic._ALIAS], {old_index})
        self.assertEqual(set(self.server.indices), {old_index})
        self.assertEqual(self.all_documents(), original)

    def test_sync_updates_deletes_and_recovers_after_partial_bulk_failure(self):
        original = [
            {"id": "a", "summary": "保持不变", "project": "p"},
            {"id": "b", "summary": "旧版本", "project": "p", "tags": ["旧"]},
            {"id": "c", "summary": "应当删除", "project": "p"},
        ]
        elastic.rebuild(original)
        index = next(iter(self.server.aliases[elastic._ALIAS]))
        desired = [
            original[0],
            {"id": "b", "summary": "新版本已恢复", "project": "p", "tags": ["新"]},
            {"id": "d", "summary": "新增文档", "project": "p"},
        ]
        self.server.fail_bulk_item_once = "b"
        with self.assertRaises(elastic.ElasticError):
            elastic.sync(desired)
        self.assertNotEqual(self.server.indices[index]["b"], desired[1])
        recovered = elastic.sync(desired)
        self.assertEqual(self.server.indices[index], {item["id"]: item for item in desired})
        self.assertEqual(recovered["indexed"], 1)
        unchanged = elastic.sync(desired)
        self.assertEqual((unchanged["indexed"], unchanged["deleted"], unchanged["unchanged"]), (0, 0, 3))
        removed = elastic.sync([])
        self.assertEqual((removed["count"], removed["deleted"]), (0, 3))
        self.assertEqual(self.server.indices[index], {})
        empty_alias = next(iter(self.server.aliases[elastic._ALIAS]))
        self.assertEqual(empty_alias, index)

    def test_sync_without_alias_rebuilds_and_scan_paginates(self):
        report = elastic.sync(self.documents())
        self.assertEqual(report["count"], 3)
        self.assertEqual(len(self.server.indices), 1)
        with patch.object(elastic, "_SCAN_BATCH", 1):
            result = elastic.sync(self.documents())
        self.assertEqual(result["unchanged"], 3)
        self.assertTrue(any(request["path"] == "/_search/scroll" for request in self.server.requests))
        self.assertFalse(self.server.scrolls)

    def test_optional_null_fields_round_trip(self):
        document = {key: None for key in elastic._DOCUMENT_FIELDS}
        document["id"] = "nullable"
        document["tags"] = []
        elastic.rebuild([document])
        self.assertEqual(elastic.search(""), [document])
        self.assertEqual(elastic.sync([document])["unchanged"], 1)

    def test_redirect_timeout_and_service_failure_are_not_silently_accepted(self):
        elastic.rebuild(self.documents())
        self.server.redirect_next = True
        with self.assertRaisesRegex(elastic.ElasticError, "redirect|302"):
            elastic.search("迁移")
        self.assertFalse(self.server.redirect_followed)
        self.server.fail_search_once = True
        with self.assertRaises(elastic.ElasticError):
            elastic.search("迁移")
        with patch.object(elastic._OPENER, "open", side_effect=URLError("timed out")) as opening:
            with self.assertRaisesRegex(elastic.ElasticError, "URLError"):
                elastic.search("迁移")
            self.assertEqual(opening.call_args.kwargs["timeout"], elastic._TIMEOUT_SECONDS)

    def test_opt_in_api_key_is_header_only_and_never_follows_redirect(self):
        elastic.rebuild(self.documents())
        fixture_value = "unit-test-encoded-key"
        self.server.auth_expected = "ApiKey " + fixture_value
        with patch.dict(os.environ, {"AMEM_ES_API_KEY": fixture_value}):
            result = elastic.search("synthetic")
            self.assertEqual(result, [])
            self.assertTrue(self.server.auth_matched)
            self.assertNotIn(fixture_value, repr(self.server.requests))
            self.server.redirect_next = True
            with self.assertRaises(elastic.ElasticError) as raised:
                elastic.search("synthetic")
            self.assertNotIn(fixture_value, str(raised.exception))
            self.assertFalse(self.server.redirect_followed)
        with patch.dict(os.environ, {"AMEM_ES_URL": "", "AMEM_ES_API_KEY": fixture_value}):
            self.assertFalse(elastic.enabled())
            with self.assertRaises(elastic.ElasticDisabledError):
                elastic.search("synthetic")
        with patch.dict(os.environ, {"AMEM_ES_API_KEY": fixture_value + "\nnope"}):
            with self.assertRaises(elastic.ElasticConfigError) as raised:
                elastic.search("synthetic")
            self.assertNotIn(fixture_value, str(raised.exception))

    def test_bulk_payload_contains_only_schema_fields(self):
        document = dict(self.documents()[0], source_day="2026-01-01")
        elastic.rebuild([document])
        bulk = next(request for request in self.server.requests if request["path"].endswith("/_bulk"))
        lines = [json.loads(line) for line in bulk["raw"].decode("utf-8").splitlines()]
        self.assertEqual(lines[1], document)
        self.assertEqual(set(lines[1]), set(elastic._DOCUMENT_FIELDS))
        self.assertEqual(bulk["raw"].count(b"ElasticSearch_Client"), 1)
        before = len(self.server.requests)
        self.assertEqual(elastic.search("x", limit=0), [])
        self.assertEqual(len(self.server.requests), before)
        for value in (-1, 10001, True):
            with self.subTest(limit=value), self.assertRaises(ValueError):
                elastic.search("x", limit=value)


@unittest.skipUnless(
    os.environ.get("AMEM_ES_INTEGRATION") == "1" and os.environ.get("AMEM_ES_URL"),
    "set AMEM_ES_INTEGRATION=1 and a loopback AMEM_ES_URL for isolated real ES tests",
)
class RealElasticsearchTest(unittest.TestCase):
    """Opt-in integration test using a UUID alias, never the production alias."""

    def setUp(self):
        self.alias = "amem-test-" + uuid.uuid4().hex
        self.client = elastic._ElasticClient(os.environ["AMEM_ES_URL"], alias=self.alias)
        self.addCleanup(self._remove_test_indices)

    def _remove_test_indices(self):
        try:
            response = self.client._request(
                "GET", f"/_cat/indices/{self.alias}-*",
                query={"format": "json", "h": "index"}, allow_not_found=True,
            ) or []
            for row in response:
                index = row.get("index", "")
                if index.startswith(self.alias + "-"):
                    self.client._request("DELETE", "/" + index)
        except elastic.ElasticError:
            pass

    def test_real_rebuild_search_and_sync(self):
        documents = ElasticTest.documents()
        self.client.rebuild(documents)
        self.assertEqual(self.client.search("目录迁移", project="alpha"), [documents[0]])
        self.assertEqual(self.client.search("", tags=("部署", "v2")), [documents[0]])
        self.assertEqual(self.client.search("DEMO-42", project="alpha")[0]["id"], "one")
        desired = [documents[0], documents[2], {"id": "four", "summary": "新增的短摘要"}]
        self.client.sync(desired)
        self.assertEqual(
            {item["id"] for item in self.client.search("", limit=10)},
            {"one", "three", "four"},
        )
        self.client.rebuild([documents[1]])
        self.assertEqual(self.client.search("DEMO-42"), [documents[1]])
        self.assertLessEqual(len(self.client._alias_indices()), 1)


if __name__ == "__main__":
    unittest.main()
