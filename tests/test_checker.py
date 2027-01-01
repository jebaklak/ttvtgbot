import json
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from test_models import (
    MODELS, ORIGINATOR, USER_AGENT, Provider, check_model, extract_text, fetch_available_models,
    load_providers, read_json_response, read_response,
)


def api_response(status=200, events=None, data=None, text=""):
    response = requests.Response()
    response.status_code = status
    response._content_consumed = True
    if data is not None:
        response.headers["Content-Type"] = "application/json"
        response._content = json.dumps(data).encode()
    else:
        response.headers["Content-Type"] = "text/event-stream"
        response._content = (
            "\n\n".join("data: " + json.dumps(event) for event in events)
            if events is not None else text
        ).encode()
    return response


class ConfigTests(unittest.TestCase):
    def test_defaults_only_contain_sixth_generation(self):
        self.assertTrue(MODELS)
        self.assertTrue(all(model.startswith("gpt-6") for model in MODELS))
        self.assertNotIn("api_key=", repr(load_providers({})["xingchi"]))

    def test_env_example_matches_default_model_list(self):
        example = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
        models = next(line.split("=", 1)[1] for line in example.splitlines() if line.startswith("XINGCHI_MODELS="))
        self.assertEqual(models.split(","), MODELS)

    def test_default_user_agent_and_originator_are_codex(self):
        provider = load_providers({})["xingchi"]
        self.assertEqual(provider.user_agent, "codex_cli_rs/0.180.0")
        self.assertEqual(provider.originator, "codex_cli_rs")
        overridden = load_providers({"MODEL_CHECK_USER_AGENT": "custom/1.0",
                                     "MODEL_CHECK_ORIGINATOR": "custom_originator"})["xingchi"]
        self.assertEqual((overridden.user_agent, overridden.originator), ("custom/1.0", "custom_originator"))

    def test_independent_provider_keys_and_models(self):
        providers = load_providers({
            "MODEL_PROVIDERS": "xingchi,second", "XINGCHI_API_KEY": "first-test-key",
            "SECOND_API_KEY": "second-test-key", "SECOND_BASE_URL": "https://example.test/v1/",
            "SECOND_API_TYPE": "chat_completions", "SECOND_MODELS": "gpt-6,gpt-6-sol,gpt-6",
        })
        self.assertEqual(providers["xingchi"].api_key, "first-test-key")
        self.assertEqual(providers["second"].api_key, "second-test-key")
        self.assertEqual(providers["second"].models, ("gpt-6", "gpt-6-sol"))
        self.assertEqual(providers["second"].base_url, "https://example.test/v1")
        self.assertEqual(providers["second"].api_type, "chat_completions")
        self.assertNotIn("second-test-key", repr(providers["second"]))

    def test_no_telegram_token_fallback_for_provider_keys(self):
        provider = load_providers({"TELEGRAM_BOT_TOKEN": "telegram-test-token"})["xingchi"]
        self.assertEqual(provider.api_key, "")

    def test_invalid_configuration_is_rejected(self):
        for env in (
            {"MODEL_PROVIDERS": ""}, {"MODEL_PROVIDERS": "xingchi,xingchi"},
            {"MODEL_PROVIDERS": "all"}, {"MODEL_PROVIDERS": "bad-id"},
            {"MODEL_PROVIDERS": "second"}, {"XINGCHI_BASE_URL": "file:///etc/passwd"},
            {"XINGCHI_BASE_URL": "https://user:pass@example.test/v1"},
            {"XINGCHI_BASE_URL": "https://example.test/v1?key=test"},
            {"XINGCHI_API_TYPE": "invalid"}, {"XINGCHI_MODELS": " , "},
            {"XINGCHI_MODELS": "bad model"},
        ):
            with self.subTest(env=env), self.assertRaises(ValueError):
                load_providers(env)


class ResponseTests(unittest.TestCase):
    def test_responses_stream(self):
        response = api_response(events=[
            {"type": "response.output_text.delta", "delta": "O"},
            {"type": "response.output_text.delta", "delta": "K"},
            {"type": "response.completed", "response": {}},
        ])
        self.assertEqual(read_response(response), ("WORKING", "OK"))

    def test_terminal_event_does_not_wait_for_connection_close(self):
        def events():
            yield b'data: {"type":"response.completed","response":{"output_text":"OK"}}'
            raise AssertionError("Read beyond terminal event")
        response = Mock(headers={})
        response.iter_lines.return_value = events()
        self.assertEqual(read_response(response), ("WORKING", "OK"))

    def test_nested_json_response(self):
        response = api_response(data={"output": [{"content": [{"type": "output_text", "text": "OK"}]}]})
        self.assertEqual(read_response(response), ("WORKING", "OK"))

    def test_chat_stream(self):
        response = api_response(events=[
            {"choices": [{"delta": {"content": "OK"}, "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        ])
        self.assertEqual(read_response(response), ("WORKING", "OK"))

    def test_incomplete_and_empty_are_not_working(self):
        response = api_response(events=[{"type": "response.incomplete", "response": {"output_text": "O"}}])
        self.assertEqual(read_response(response)[0], "WARNING")
        self.assertEqual(read_response(api_response(text=""))[0], "WARNING")
        self.assertEqual(read_json_response([])[0], "WARNING")

    def test_stream_and_json_errors_are_not_working(self):
        self.assertEqual(read_response(api_response(events=[{"error": {"message": "denied"}}]))[0], "ERROR")
        self.assertEqual(read_json_response({"error": {"message": "denied"}})[0], "ERROR")
        self.assertEqual(read_response(api_response(events=[{"type": "response.failed"}]))[0], "ERROR")

    def test_malformed_events_are_ignored(self):
        response = api_response(text='event: ping\n\ndata: invalid\n\ndata: []\n\ndata: [DONE]\n')
        self.assertEqual(read_response(response)[0], "WARNING")
        self.assertEqual(extract_text({"output": [None, {"content": [None]}]}), "")


class ModelListTests(unittest.TestCase):
    def setUp(self):
        self.provider = Provider("xingchi", "https://example.test/v1", "private-test-api-key", ("gpt-6",))
        get_patch = patch("test_models.requests.get")
        self.get = get_patch.start()
        self.addCleanup(get_patch.stop)

    def test_models_endpoint_request_and_parsing(self):
        self.get.return_value = api_response(data={"data": [
            {"id": "gpt-6"}, {"id": "gpt-6-sol"}, {"id": "gpt-6"}, {"name": "alias"},
            {"id": "bad model"}, {"id": 123}, "plain-model",
        ]})
        self.assertEqual(fetch_available_models(self.provider),
                         (("gpt-6", "gpt-6-sol", "alias", "plain-model"), None))
        args, kwargs = self.get.call_args
        self.assertEqual(args[0], "https://example.test/v1/models")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer private-test-api-key")
        self.assertEqual(kwargs["headers"]["User-Agent"], USER_AGENT)
        self.assertEqual(kwargs["headers"]["originator"], ORIGINATOR)
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(self.get.call_count, 1)

    def test_models_accepts_raw_list_and_models_field(self):
        for payload in ([{"id": "m1"}], {"models": [{"id": "m1"}]},
                        {"data": [], "models": ["m1"]}):
            with self.subTest(payload=payload):
                self.get.return_value = api_response(data=payload)
                self.assertEqual(fetch_available_models(self.provider), (("m1",), None))

    def test_http_error_redacts_key_and_is_not_retried(self):
        self.get.return_value = api_response(401, text="Invalid key: private-test-api-key")
        models, error = fetch_available_models(self.provider)
        self.assertEqual(models, ())
        self.assertIn("HTTP 401", error)
        self.assertIn("[REDACTED]", error)
        self.assertNotIn("private-test-api-key", error)
        self.assertEqual(self.get.call_count, 1)

    def test_invalid_json_network_and_empty_responses(self):
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response._content = b"not json"
        response._content_consumed = True
        self.get.return_value = response
        self.assertIn("не является JSON", fetch_available_models(self.provider)[1])

        self.get.side_effect = requests.ConnectionError("failed private-test-api-key")
        error = fetch_available_models(self.provider)[1]
        self.assertIn("Ошибка запроса /models", error)
        self.assertIn("[REDACTED]", error)
        self.assertNotIn("private-test-api-key", error)

        self.get.side_effect = None
        for payload in ({}, {"data": []}, []):
            with self.subTest(payload=payload):
                self.get.return_value = api_response(data=payload)
                models, error = fetch_available_models(self.provider)
                self.assertEqual(models, ())
                self.assertIsNotNone(error)

    def test_pre_cancelled_models_request(self):
        event = threading.Event()
        event.set()
        self.assertEqual(fetch_available_models(self.provider, event), ((), "Проверка отменена"))
        self.get.assert_not_called()


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.provider = Provider("xingchi", "https://example.test/v1", "private-test-api-key", ("gpt-6",))
        self.post_patch = patch("test_models.requests.post")
        self.post = self.post_patch.start()
        self.addCleanup(self.post_patch.stop)
        self.event = Mock()
        self.event.is_set.return_value = False
        self.event.wait.return_value = False

    def test_responses_request(self):
        self.post.return_value = api_response(data={"output_text": "OK"})
        self.assertEqual(check_model("gpt-6", self.provider), ("WORKING", "OK"))
        args, kwargs = self.post.call_args
        self.assertEqual(args[0], "https://example.test/v1/responses")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer private-test-api-key")
        self.assertEqual(kwargs["headers"]["User-Agent"], USER_AGENT)
        self.assertEqual(kwargs["headers"]["originator"], ORIGINATOR)
        self.assertEqual(kwargs["headers"]["User-Agent"], "codex_cli_rs/0.180.0")
        self.assertEqual(kwargs["headers"]["originator"], "codex_cli_rs")
        self.assertEqual(kwargs["json"]["model"], "gpt-6")
        self.assertFalse(kwargs["json"]["store"])
        self.assertFalse(kwargs["allow_redirects"])

    def test_chat_request(self):
        provider = Provider("second", "https://example.test/v1", "second-test-key", ("gpt-6",), "chat_completions")
        self.post.return_value = api_response(data={"choices": [{"message": {"content": "OK"}}]})
        self.assertEqual(check_model("gpt-6", provider)[0], "WORKING")
        args, kwargs = self.post.call_args
        self.assertEqual(args[0], "https://example.test/v1/chat/completions")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer second-test-key")
        self.assertIn("messages", kwargs["json"])
        self.assertNotIn("input", kwargs["json"])

    def test_missing_key_does_not_make_request(self):
        provider = Provider("xingchi", "https://example.test/v1", "", ("gpt-6",))
        self.assertIn("XINGCHI_API_KEY", check_model("gpt-6", provider)[1])
        self.post.assert_not_called()

    def test_auth_errors_are_not_retried_and_key_is_redacted(self):
        self.post.return_value = api_response(401, text="Invalid key: " + self.provider.api_key)
        status, details = check_model("gpt-6", self.provider)
        self.assertEqual(status, "ERROR")
        self.assertNotIn(self.provider.api_key, details)
        self.assertIn("[REDACTED]", details)
        self.post.assert_called_once()

    def test_redaction_happens_before_truncation(self):
        self.post.return_value = api_response(403, text="x" * 275 + self.provider.api_key)
        details = check_model("gpt-6", self.provider)[1]
        self.assertNotIn("private-test", details)
        self.assertLessEqual(len(details), 300)

    def test_transient_errors_are_retried(self):
        self.post.side_effect = [api_response(503, text="retry"), api_response(data={"output_text": "OK"})]
        self.assertEqual(check_model("gpt-6", self.provider, self.event)[0], "WORKING")
        self.assertEqual(self.post.call_count, 2)
        self.event.wait.assert_called_once_with(2)

    def test_rate_limit_wait_can_be_cancelled(self):
        self.post.return_value = api_response(429, text="rate limit")
        self.event.wait.return_value = True
        self.assertEqual(check_model("gpt-6", self.provider, self.event)[0], "CANCELLED")
        self.event.wait.assert_called_once_with(15)
        self.post.assert_called_once()

    def test_network_failure_retries_are_bounded(self):
        self.post.side_effect = requests.ConnectionError("connection failed")
        self.assertEqual(check_model("gpt-6", self.provider, self.event)[0], "CONNECTION ERROR")
        self.assertEqual(self.post.call_count, 4)
        self.assertEqual(self.event.wait.call_count, 3)

    def test_cancel_before_request(self):
        event = threading.Event()
        event.set()
        self.assertEqual(check_model("gpt-6", self.provider, event)[0], "CANCELLED")
        self.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
