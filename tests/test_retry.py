import unittest
from contextlib import contextmanager
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from amem.knowledge import _extract
from amem.llm import ModelError
from amem.tb_distill import (
    RETRY_BACKOFF_SECONDS,
    RETRY_MAX_ATTEMPTS,
    is_transient_failure,
    retry_transient,
    tb_completion_pool,
)


class TransientFailureTest(unittest.TestCase):
    def test_timeout_retries_once_then_succeeds(self):
        completion = Mock(side_effect=[
            ModelError("模型请求或 JSON 响应失败（TimeoutError）"),
            {"facts": []},
        ])
        data = {"source": "chunk-1"}
        with patch("amem.tb_distill.time.sleep") as sleep:
            result = retry_transient(lambda: completion("instruction", data))
        self.assertEqual(result, {"facts": []})
        self.assertEqual(completion.call_count, 2)
        sleep.assert_called_once_with(RETRY_BACKOFF_SECONDS)

    def test_explicit_429_and_temporary_service_failure_are_retryable(self):
        for message in ("HTTP 429 Too Many Requests", "HTTP 503 Service Unavailable", "服务临时不可用"):
            with self.subTest(message=message):
                completion = Mock(side_effect=[ModelError(message), {"facts": []}])
                sleep = Mock()
                result = retry_transient(lambda: completion("instruction", {}), sleep=sleep)
                self.assertEqual(result, {"facts": []})
                self.assertEqual(completion.call_count, 2)
                self.assertEqual(sleep.call_count, 1)

    def test_permanent_failures_do_not_retry(self):
        messages = (
            "知识条目缺少可在原文核验的摘录或关键词",
            "Moark 无权限",
            "提炼响应缺少有效的 facts 数组",
            "模型响应必须是 JSON 对象",
        )
        for message in messages:
            with self.subTest(message=message):
                completion = Mock(side_effect=ModelError(message))
                sleep = Mock()
                with self.assertRaises(ModelError) as raised:
                    retry_transient(lambda: completion("instruction", {}), sleep=sleep)
                self.assertEqual(completion.call_count, 1)
                sleep.assert_not_called()
                self.assertIn(message, str(raised.exception))

    def test_exhausted_retry_stops_at_limit_and_keeps_both_reasons(self):
        first = ModelError("模型请求失败（TimeoutError）")
        second = ModelError("HTTP 503 Service Unavailable")
        completion = Mock(side_effect=[first, second])
        sleep = Mock()
        with self.assertRaises(ModelError) as raised:
            retry_transient(lambda: completion("instruction", {}), sleep=sleep)
        self.assertEqual(completion.call_count, RETRY_MAX_ATTEMPTS)
        self.assertEqual(sleep.call_count, RETRY_MAX_ATTEMPTS - 1)
        text = str(raised.exception)
        self.assertIn("TimeoutError", text)
        self.assertIn("503", text)
        self.assertFalse(getattr(raised.exception, "transient", False))

    def test_retry_that_hits_a_permanent_failure_keeps_the_first_reason(self):
        completion = Mock(side_effect=[
            ModelError("请求超时"),
            ModelError("知识条目结构无效"),
        ])
        sleep = Mock()
        with self.assertRaises(ModelError) as raised:
            retry_transient(lambda: completion("instruction", {}), sleep=sleep)
        self.assertEqual(completion.call_count, 2)
        sleep.assert_called_once_with(RETRY_BACKOFF_SECONDS)
        self.assertIn("请求超时", str(raised.exception))
        self.assertIn("结构无效", str(raised.exception))
        self.assertFalse(getattr(raised.exception, "transient", False))

    def test_successful_call_is_not_repeated(self):
        completion = Mock(return_value={"facts": []})
        sleep = Mock()
        result = retry_transient(lambda: completion("instruction", {}), sleep=sleep)
        self.assertEqual(result, {"facts": []})
        self.assertEqual(completion.call_count, 1)
        sleep.assert_not_called()

    def test_retry_is_scoped_to_the_failed_chunk(self):
        calls = []

        def completion(_instruction, data):
            chunk = data["source"]
            calls.append(chunk)
            if chunk.strip() == "beta" and calls.count(chunk) == 1:
                raise ModelError("请求超时")
            evidence = chunk.strip()
            return {"facts": [{
                "summary": f"fact {evidence}", "keywords": ["fixture"], "evidence": evidence,
            }]}

        result = _extract(
            "alpha\nbeta",
            completion=lambda instruction, data: retry_transient(
                lambda: completion(instruction, data)
            ),
            chunk_size=6,
        )
        self.assertEqual([fact["summary"] for fact in result], ["fact alpha", "fact beta"])
        self.assertEqual(calls.count("alpha"), 1)
        self.assertEqual(calls.count("\nbeta"), 2)


class CompletionPoolTest(unittest.TestCase):
    def test_pool_retries_submission_once_for_transient_model_failure(self):
        submit = Mock(side_effect=[ModelError("请求超时"), {"facts": []}])

        @contextmanager
        def fake_pool(_concurrency):
            yield submit

        with patch("amem.tb_distill.tb_task_pool", fake_pool), patch(
            "amem.tb_distill.time.sleep"
        ) as sleep:
            with tb_completion_pool(2) as complete:
                result = complete("instruction", {"source": "chunk"})
        self.assertEqual(result, {"facts": []})
        self.assertEqual(submit.call_count, 2)
        self.assertEqual(sleep.call_count, 1)
        for call in submit.call_args_list:
            self.assertEqual(call.args[0], "amem 知识提炼")

    def test_pool_does_not_retry_permanent_submission_failure(self):
        submit = Mock(side_effect=ModelError("知识条目缺少可在原文核验的摘录"))

        @contextmanager
        def fake_pool(_concurrency):
            yield submit

        with patch("amem.tb_distill.tb_task_pool", fake_pool):
            with tb_completion_pool(2) as complete:
                with self.assertRaises(ModelError):
                    complete("instruction", {"source": "chunk"})
        self.assertEqual(submit.call_count, 1)


class ClassificationTest(unittest.TestCase):
    def test_status_codes_and_response_shape(self):
        self.assertTrue(is_transient_failure(ModelError("HTTP 429 Too Many Requests")))
        self.assertTrue(is_transient_failure(TimeoutError("timed out")))
        self.assertFalse(is_transient_failure(ModelError("HTTP 403 Forbidden")))
        self.assertFalse(is_transient_failure(ModelError("知识条目结构无效")))
        self.assertFalse(is_transient_failure(ModelError("模型请求或 JSON 响应失败（HTTPError）")))

    def test_wrapped_http_status_uses_the_original_cause(self):
        def wrapped(code):
            try:
                raise HTTPError("https://example.invalid/v1/chat", code, "failure", {}, None)
            except HTTPError as exc:
                try:
                    raise ModelError("模型请求或 JSON 响应失败（HTTPError）") from exc
                except ModelError as error:
                    return error

        self.assertTrue(is_transient_failure(wrapped(429)))
        self.assertFalse(is_transient_failure(wrapped(403)))


if __name__ == "__main__":
    unittest.main()
