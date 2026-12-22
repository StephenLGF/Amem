"""Hermetic cross-agent acceptance tests for candidate admission.

Every write targets a TemporaryDirectory Vault.  Model calls go only to the
loopback OpenAI-compatible double below; the production Vault, user model
configuration, and external network are never used.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "amem"
PROJECT = "acceptance-demo"
EVIDENCE = "蓝莓缓存清理需要双人复核。"
QUESTION = "蓝莓缓存清理需要什么？"


class LoopbackExamModel:
    """Deterministic local model for extraction and three exam phases."""

    def __init__(self):
        self.exam_pass = True
        self.blind_answer = EVIDENCE
        self.calls = []
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path != "/v1/chat/completions":
                    self.send_error(404)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    request = json.loads(self.rfile.read(length).decode("utf-8"))
                    instruction = request["messages"][0]["content"]
                    data = json.loads(request["messages"][1]["content"])
                    if "把资料提炼成可复用事实" in instruction:
                        phase = "distill"
                        if EVIDENCE not in data["source"]:
                            raise ValueError("synthetic evidence missing from extraction input")
                        answer = {"facts": [{
                            "summary": EVIDENCE,
                            "keywords": ["蓝莓", "缓存清理", "双人复核"],
                            "evidence": EVIDENCE,
                        }]}
                    elif "独立命题人" in instruction:
                        phase = "questioning"
                        answer = {"questions": [{
                            "id": "q1",
                            "question": QUESTION,
                            "answer": data["candidate_evidence"],
                            "evidence": data["candidate_evidence"],
                            "direction": "neutral",
                            "number": "",
                            "conditions": [],
                        }]}
                    elif "盲答考生" in instruction:
                        phase = "blind_answering"
                        answer = {"answers": [
                            {"id": item["id"], "answer": owner.blind_answer}
                            for item in data["questions"]
                        ]}
                    elif "独立判卷人" in instruction:
                        phase = "grading"
                        passed = owner.exam_pass
                        answer = {"passed": passed, "results": [{
                            "id": "q1",
                            "answer_correct": passed,
                            "candidate_supported": passed,
                            "evidence": data["candidate_evidence"],
                            "direction": "neutral",
                            "number": "",
                            "conditions": [],
                            "reason": "" if passed else "synthetic definitive rejection",
                        }]}
                    else:
                        raise ValueError("unexpected model instruction")
                    with owner._lock:
                        owner.calls.append({"phase": phase, "data": data})
                except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                    self.send_error(400, str(exc))
                    return
                payload = json.dumps({
                    "choices": [{"message": {"content": json.dumps(answer, ensure_ascii=False)}}],
                }, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, _format, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return "http://127.0.0.1:%d/v1" % self.server.server_port

    def phases(self):
        with self._lock:
            return [item["phase"] for item in self.calls]

    def call(self, phase):
        with self._lock:
            return next(item["data"] for item in self.calls if item["phase"] == phase)

    def close(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()


class ExamAcceptanceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="amem-exam-acceptance-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "vault-a"
        self.repo.mkdir()
        home = self.root / "home"
        home.mkdir()
        self.model = LoopbackExamModel()
        self.addCleanup(self.model.close)

        self.env = dict(os.environ)
        for name in list(self.env):
            if (name.startswith("AMEM_") or name.startswith("GIT_CONFIG_")
                    or name in {"MOARK_API_KEY", "PYTHONPATH", "PYTHON"}):
                self.env.pop(name, None)
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            self.env.pop(name, None)
        self.env.update({
            "HOME": str(home),
            "PYTHON": sys.executable,
            "PYTHONDONTWRITEBYTECODE": "1",
            "AMEM_LLM_BASE_URL": self.model.base_url,
            "AMEM_LLM_MODEL": "loopback-acceptance-model",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        })

    def run_cli(self, *args, repo=None, expected=0):
        vault = repo or self.repo
        completed = subprocess.run(
            [str(CLI), *[str(arg) for arg in args], "--memory-repo", str(vault)],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=30,
        )
        detail = "stdout=%s\nstderr=%s" % (completed.stdout, completed.stderr)
        self.assertEqual(completed.returncode, expected, detail)
        self.assertEqual(completed.stderr, "", detail)
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            self.fail("CLI did not return JSON: %s (%s)" % (detail, exc))

    def run_mcp(self, repo, requests):
        wire = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in requests)
        completed = subprocess.run(
            [str(CLI), "mcp", "--memory-repo", str(repo)],
            cwd=self.root,
            env=self.env,
            input=wire,
            text=True,
            capture_output=True,
            timeout=30,
        )
        detail = "stdout=%s\nstderr=%s" % (completed.stdout, completed.stderr)
        self.assertEqual(completed.returncode, 0, detail)
        self.assertEqual(completed.stderr, "", detail)
        responses = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
        return {item["id"]: item for item in responses}

    def tool_payload(self, response):
        self.assertNotIn("error", response, response)
        result = response["result"]
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def rows(self, sql, parameters=(), repo=None):
        database = (repo or self.repo) / ".amem" / "knowledge.sqlite3"
        if not database.is_file():
            return []
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(sql, parameters)]

    def stage_via_real_cli(self):
        source = self.root / "codex-source.md"
        source.write_text("# 跨 Agent 验收材料\n\n" + EVIDENCE + "\n", encoding="utf-8")
        ingested = self.run_cli(
            "ingest", source, "--project", PROJECT, "--agent", "codex", "--json",
        )
        self.assertEqual(ingested["state"], "pending", ingested)
        stored_source = Path(ingested["path"])
        self.assertTrue(stored_source.is_relative_to(self.repo))
        self.assertEqual(stored_source.parent, self.repo / "sessions" / "inputs")

        distilled = self.run_cli("distill", "--limit", "1", "--project", PROJECT, "--json")
        self.assertEqual(distilled["mode"], "llm", distilled)
        self.assertEqual(distilled["processed"], 1, distilled)
        self.assertEqual(distilled["prepared_candidates"], 1, distilled)
        self.assertEqual(distilled["extracted"], 0, distilled)
        self.assertEqual(distilled["errors"], [], distilled)

        listed = self.run_cli("exam", "list", "--project", PROJECT, "--json")
        self.assertEqual(listed["count"], 1, listed)
        candidate = listed["candidates"][0]
        self.assertEqual(candidate["origin"], "distill")
        self.assertEqual(candidate["status"], "awaiting_exam")
        self.assertTrue(candidate["exam_eligible"], candidate)
        self.assertEqual(self.rows("SELECT id FROM fact"), [])
        return candidate, stored_source

    def test_default_exam_never_runs_legacy_model(self):
        candidate, _ = self.stage_via_real_cli()
        result = self.run_cli("exam", "run", candidate["id"], "--project", PROJECT,
                              "--json", expected=1)
        self.assertEqual(result["outcome"], "not_eligible")
        self.assertEqual(self.model.phases(), ["distill"])

    def test_cli_lifecycle_formal_lookup_and_changed_evidence_withdrawal(self):
        self.env["AMEM_LEGACY_EXAM"] = "1"  # Explicit migration-only route.
        self.assertNotIn("AMEM_PUBLISH_MODE", self.env)  # exercise the staged default
        candidate, stored_source = self.stage_via_real_cli()
        candidate_id = candidate["id"]

        examined = self.run_cli("exam", "run", candidate_id, "--project", PROJECT, "--json")
        self.assertTrue(examined["passed"], examined)
        self.assertFalse(examined["promoted"])
        self.assertFalse(examined["formal_written"])
        self.assertEqual(
            self.model.phases(),
            ["distill", "questioning", "blind_answering", "grading"],
        )
        blind = self.model.call("blind_answering")
        self.assertEqual(set(blind), {"questions", "source"})
        self.assertEqual(set(blind["questions"][0]), {"id", "question"})
        self.assertNotIn(EVIDENCE, blind["questions"][0]["question"])
        self.assertEqual(self.rows("SELECT id FROM fact"), [])

        prepared = self.run_cli(
            "ask", "蓝莓缓存如何清理？", "--keywords", "蓝莓 缓存清理",
            "--project", PROJECT, "--no-llm", "--json",
        )
        self.assertTrue(any(item.get("quote") == EVIDENCE and not item.get("certified", item.get("verified", False))
                            for item in prepared["evidence"]), prepared)
        self.assertEqual(self.rows("SELECT id FROM fact"), [])

        promoted = self.run_cli(
            "exam", "promote", candidate_id, "--project", PROJECT,
            "--operator", "acceptance-human", "--json",
        )
        self.assertTrue(promoted["promoted"], promoted)
        self.assertTrue(promoted["formal_written"])
        self.assertTrue(promoted["fts_indexed"])
        projection = self.repo / promoted["note_path"]
        self.assertTrue(projection.is_file())
        facts = self.rows("SELECT id,summary,evidence FROM fact")
        self.assertEqual([(row["id"], row["summary"], row["evidence"]) for row in facts],
                         [(promoted["fact_id"], EVIDENCE, EVIDENCE)])

        formal = self.run_cli(
            "ask", "蓝莓缓存如何清理？", "--keywords", "蓝莓 缓存清理",
            "--project", PROJECT, "--no-llm", "--json",
        )
        self.assertNotEqual(formal.get("knowledge_tier"), "prepared", formal)
        self.assertTrue(any(item.get("quote") == EVIDENCE for item in formal["evidence"]), formal)

        # Simulate an upstream evidence edit only inside this disposable Vault.
        stored_source.write_text(
            stored_source.read_text(encoding="utf-8") + "\n证据已被新版本替换。\n",
            encoding="utf-8",
        )
        calls_before_recheck = self.model.phases()
        rechecked = self.run_cli(
            "exam", "recheck", candidate_id, "--project", PROJECT, "--json", expected=1,
        )
        self.assertEqual(rechecked["reason"], "source_fingerprint_mismatch", rechecked)
        self.assertEqual(rechecked["recheck_outcome"], "quarantined")
        self.assertTrue(rechecked["isolated"])
        self.assertTrue(rechecked["fact_deleted"])
        self.assertEqual(rechecked["publication_after"], "revoked")
        self.assertFalse(rechecked["promoted"])
        self.assertFalse(rechecked["formal_written"])
        self.assertEqual(self.model.phases(), calls_before_recheck)  # stale evidence reaches no model
        self.assertEqual(self.rows("SELECT id FROM fact"), [])
        self.assertFalse(projection.exists())

        after = self.run_cli(
            "ask", "蓝莓缓存如何清理？", "--keywords", "蓝莓 缓存清理",
            "--project", PROJECT, "--no-llm", "--json",
        )
        self.assertFalse(any(item.get("quote") == EVIDENCE for item in after["evidence"]), after)
        shown = self.run_cli("exam", "show", candidate_id, "--json")
        self.assertEqual(shown["publication"]["state"], "revoked")
        self.assertEqual(
            [item["action"] for item in reversed(shown["publication_audits"])],
            ["promoted", "revoked"],
        )

    def test_mcp_high_priority_inferred_and_cross_agent_vault_isolation(self):
        other_repo = self.root / "vault-b"
        other_repo.mkdir()
        high_summary = "紫茶发布窗口需要双人确认。"
        inferred_summary = "紫茶缓存清理可能导致发布延迟。"
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "memory_submit",
                "arguments": {
                    "kind": "daily", "agent": "codex", "project": PROJECT,
                    "key": "acceptance-high", "title": "高优对话",
                    "summary": high_summary, "status": "done", "priority": "high",
                    "evidence": [{"type": "session", "ref": "session://codex/acceptance-high"}],
                },
            }},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "memory_submit",
                "arguments": {
                    "kind": "daily", "agent": "claude", "project": PROJECT,
                    "key": "acceptance-inferred", "title": "推断记录",
                    "summary": inferred_summary, "status": "done", "claim_kind": "inferred",
                    "evidence": [{"type": "file", "ref": "fixtures/inference.md"}],
                },
            }},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                "name": "memory_query",
                "arguments": {"query": high_summary, "project": PROJECT, "use_model": False},
            }},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                "name": "memory_query",
                "arguments": {"query": inferred_summary, "project": PROJECT, "use_model": False},
            }},
        ]
        responses = self.run_mcp(self.repo, requests)
        self.assertEqual(responses[1]["result"]["serverInfo"]["name"], "amem")
        high = self.tool_payload(responses[2])
        inferred = self.tool_payload(responses[3])
        high_query = self.tool_payload(responses[4])
        inferred_query = self.tool_payload(responses[5])

        self.assertEqual(high["priority"], "high", high)
        high_source = Path(high["session"])
        self.assertTrue(high_source.is_relative_to(self.repo))
        self.assertTrue(high_source.name.startswith("high-"))
        self.assertEqual(inferred["stage"], "prepared", inferred)
        self.assertFalse(inferred["formal_written"])
        self.assertFalse(inferred["exam_required"])
        self.assertTrue(any(
            str(item.get("source", "")).startswith("daily/") for item in high_query["evidence"]
        ), high_query)
        self.assertFalse(any(
            item.get("knowledge_tier") == "formal" or item.get("verified") is True
            for item in inferred_query["evidence"]
        ), inferred_query)
        self.assertNotIn(inferred_summary, inferred_query.get("answer", ""))
        self.assertEqual(self.model.calls, [])  # submit and read-only query never distill or examine
        self.assertEqual(self.rows("SELECT id FROM fact"), [])
        candidates = self.rows(
            "SELECT origin,status FROM prepared_candidate WHERE id=?", (inferred["candidate_id"],),
        )
        self.assertEqual(candidates, [{"origin": "submission", "status": "awaiting_exam"}])
        sources = self.rows("SELECT path,state FROM source")
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["state"], "pending")
        self.assertTrue(sources[0]["path"].startswith("sessions/inputs/high-"))

        listed = self.run_cli("exam", "list", "--all", "--json")
        self.assertEqual(listed["count"], 1)
        self.assertFalse(listed["candidates"][0]["exam_eligible"])
        self.assertEqual(
            listed["candidates"][0]["review_reason"], "submission_requires_manual_review",
        )

        # A different Agent/client pointed at another Vault cannot read Vault A.
        other = self.run_mcp(other_repo, [
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
                "name": "memory_query",
                "arguments": {"query": high_summary, "project": PROJECT, "use_model": False},
            }},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
                "name": "memory_query",
                "arguments": {"query": inferred_summary, "project": PROJECT, "use_model": False},
            }},
        ])
        for identifier in (6, 7):
            payload = self.tool_payload(other[identifier])
            self.assertEqual(payload["evidence"], [], payload)
            self.assertNotIn(high_summary, payload["answer"])
            self.assertNotIn(inferred_summary, payload["answer"])
        self.assertEqual(self.rows("SELECT id FROM fact", repo=other_repo), [])
        self.assertEqual(self.rows("SELECT id FROM prepared_candidate", repo=other_repo), [])

    def test_wrong_blind_answer_cannot_write_formal_from_real_cli(self):
        self.env["AMEM_LEGACY_EXAM"] = "1"  # Explicit migration-only route.
        candidate, _ = self.stage_via_real_cli()
        self.model.blind_answer = "蓝莓缓存清理不需要双人复核。"
        failed = self.run_cli("exam", "run", candidate["id"], "--json", expected=1)
        self.assertEqual(failed["reason"], "invalid_grading_response")
        denied = self.run_cli("exam", "promote", candidate["id"], "--json", expected=1)
        self.assertEqual(denied["reason"], "latest_exam_not_valid")
        batch = self.run_cli("exam", "batch", "--limit", "1", "--project", PROJECT,
                             "--auto-promote", "--json", expected=1)
        self.assertEqual(batch["promotion_attempted"], 0)
        self.assertEqual(self.rows("SELECT id FROM fact"), [])
        self.assertEqual(self.rows("SELECT rowid FROM fact_fts"), [])
        self.assertEqual(self.rows("SELECT candidate_id FROM candidate_publication"), [])
        self.assertEqual(list((self.repo / "knowledge" / "extracted").glob("*.md")), [])

    def test_failed_exam_rejects_promotion_and_batch_defaults_to_exam_only(self):
        self.env["AMEM_LEGACY_EXAM"] = "1"  # Explicit migration-only route.
        candidate, _ = self.stage_via_real_cli()
        candidate_id = candidate["id"]
        self.model.exam_pass = False

        failed = self.run_cli(
            "exam", "run", candidate_id, "--project", PROJECT, "--json", expected=1,
        )
        self.assertFalse(failed["passed"], failed)
        self.assertEqual(failed["reason"], "not_explicit_pass")
        self.assertFalse(failed["promoted"])
        self.assertFalse(failed["formal_written"])
        denied = self.run_cli(
            "exam", "promote", candidate_id, "--project", PROJECT, "--json", expected=1,
        )
        self.assertFalse(denied["promoted"], denied)
        self.assertEqual(denied["reason"], "latest_exam_not_valid")
        self.assertEqual(self.rows("SELECT id FROM fact"), [])
        self.assertEqual(self.rows("SELECT candidate_id FROM candidate_publication"), [])

        self.model.exam_pass = True
        batch = self.run_cli(
            "exam", "batch", "--limit", "1", "--project", PROJECT, "--json",
        )
        self.assertTrue(batch["ok"], batch)
        self.assertEqual(batch["selected"], 1)
        self.assertEqual(batch["passed"], 1)
        self.assertFalse(batch["auto_promote"])
        self.assertEqual(batch["promotion_attempted"], 0)
        self.assertEqual(batch["promoted"], 0)
        self.assertEqual(batch["formal_written"], 0)
        self.assertIsNone(batch["results"][0]["promotion"])
        self.assertEqual(self.rows("SELECT id FROM fact"), [])
        self.assertEqual(self.rows("SELECT candidate_id FROM candidate_publication"), [])
        shown = self.run_cli("exam", "show", candidate_id, "--json")
        self.assertEqual(shown["candidate"]["status"], "awaiting_exam")
        self.assertTrue(shown["valid_pass"])
        self.assertIsNone(shown["publication"])


if __name__ == "__main__":
    unittest.main()
