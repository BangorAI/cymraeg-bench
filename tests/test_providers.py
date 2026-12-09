import io
import json
import os
import unittest
import urllib.error
import urllib.response
from email.message import Message
from unittest.mock import patch

from aisteddfod_benchmarks.config import ModelConfig
from aisteddfod_benchmarks import providers


def model(provider: str, **kwargs) -> ModelConfig:
    return ModelConfig(
        "m", "M", provider, "api-model", "KEY", "https://example.test/v1",
        input_usd_per_million=1, output_usd_per_million=2,
        **kwargs,
    )


class ProviderTests(unittest.TestCase):
    def test_retry_acquires_a_slot_for_each_http_attempt(self):
        error = urllib.error.HTTPError('https://example.test', 429, 'limit',
                                       {'Retry-After': '2'}, io.BytesIO(b'{}'))
        response = io.BytesIO(b'{"choices":[{"message":{"content":"Y"},"finish_reason":"stop"}]}')
        events = []
        def send(*args, **kwargs):
            events.append('http')
            if events.count('http') == 1:
                raise error
            return response
        with (patch.dict(os.environ, {'KEY': 'secret'}),
              patch.object(providers.urllib.request, 'build_opener') as opener,
              patch.object(providers.time, 'sleep', side_effect=lambda delay: events.append(delay)),
              patch.object(providers.random, 'random', return_value=0)):
            opener.return_value.open.side_effect = send
            providers.generate(model('openai_compatible'), 's', 'u', max_tokens=8,
                               before_request=lambda: events.append('slot'))
        self.assertEqual(events, ['slot', 'http', 2, 'slot', 'http'])

    def test_redirect_acquires_another_slot(self):
        events = []

        def transport(handler, request):
            method = request.get_method()
            events.append(method)
            headers = Message()
            status = 200
            body = b'{"choices":[{"message":{"content":"Y"},"finish_reason":"stop"}]}'
            if method == "POST":
                status = 302
                headers["Location"] = "/response"
                body = b""
            response = urllib.response.addinfourl(io.BytesIO(body), headers, request.full_url, status)
            response.msg = "Test"
            return response

        with (patch.dict(os.environ, {"KEY": "secret"}),
              patch.object(providers.urllib.request.HTTPSHandler, "https_open", transport)):
            providers.generate(model("openai_compatible"), "s", "u", max_tokens=8,
                               before_request=lambda: events.append("slot"))
        self.assertEqual(events, ["slot", "POST", "slot", "GET"])

    def test_post_json_sends_user_agent_on_every_attempt(self):
        headers = {"Authorization": "Bearer test", "Content-Type": "application/json"}
        payload = {"message": "Cymraeg: ŵ"}
        with (
            patch.object(providers.urllib.request, "urlopen", side_effect=[
                TimeoutError("retry"), io.BytesIO(b'{"ok": true}')
            ]) as urlopen,
            patch.object(providers.time, "sleep"),
        ):
            response, _ = providers._post_json(
                "https://example.test/v1/chat/completions", headers, payload,
                attempts=2, timeout=7,
            )
        self.assertEqual(response, {"ok": True})
        self.assertEqual(urlopen.call_count, 2)
        for call in urlopen.call_args_list:
            request = call.args[0]
            self.assertEqual(request.get_header("User-agent"),
                             "cymraeg-bench (+https://github.com/BangorAI/cymraeg-bench)")
            self.assertEqual(request.get_header("Authorization"), "Bearer test")
            self.assertEqual(request.get_header("Content-type"), "application/json")
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(json.loads(request.data), payload)
            self.assertEqual(call.kwargs["timeout"], 7)
        self.assertEqual(headers, {
            "Authorization": "Bearer test", "Content-Type": "application/json"
        })

    def test_post_json_preserves_explicit_user_agent_case_insensitively(self):
        for name in ("User-Agent", "user-agent", "USER-AGENT"):
            with self.subTest(name=name):
                headers = {name: "custom-client/1.0"}
                with patch.object(providers.urllib.request, "urlopen",
                                  return_value=io.BytesIO(b'{}')) as urlopen:
                    providers._post_json("https://example.test", headers, {})
                request = urlopen.call_args.args[0]
                self.assertEqual(request.get_header("User-agent"), "custom-client/1.0")
                self.assertEqual(headers, {name: "custom-client/1.0"})

    def test_openrouter_response_and_cost(self):
        def fake_post(url, headers, payload, **kwargs):
            self.assertEqual(headers["Authorization"], "Bearer secret")
            self.assertEqual(payload["seed"], 1)
            return {
                "model": "upstream/model",
                "choices": [{"message": {"content": "A"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.001},
            }, 42

        with patch.dict(os.environ, {"KEY": "secret"}), patch.object(providers, "_post_json", fake_post):
            response = providers.generate(model("openrouter"), "s", "u", max_tokens=8)
        self.assertEqual(response.text, "A")
        self.assertEqual(response.model, "upstream/model")
        self.assertEqual(response.cost_usd, 0.001)

    def test_openai_extracts_output_blocks(self):
        fake = (
            {
                "model": "api-model", "status": "completed",
                "output": [{"content": [{"type": "output_text", "text": "Y"}]}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
            },
            9,
        )
        def fake_post(url, headers, payload, **kwargs):
            self.assertEqual(payload["max_output_tokens"], 16)
            return fake

        with patch.dict(os.environ, {"KEY": "secret"}), patch.object(providers, "_post_json", fake_post):
            response = providers.generate(model("openai"), "s", "u", max_tokens=8)
        self.assertEqual(response.text, "Y")
        self.assertEqual(response.cost_usd, 0.000004)

    def test_anthropic_omits_deprecated_temperature(self):
        def fake_post(url, headers, payload, **kwargs):
            self.assertNotIn("temperature", payload)
            self.assertEqual(payload["max_tokens"], 8)
            return {
                "model": "api-model",
                "content": [{"type": "text", "text": "A"}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
                "stop_reason": "end_turn",
            }, 7

        with patch.dict(os.environ, {"KEY": "secret"}), patch.object(providers, "_post_json", fake_post):
            response = providers.generate(model("anthropic"), "s", "u", max_tokens=8)
        self.assertEqual(response.text, "A")

    def test_anthropic_controls_effort_and_minimum_output_budget(self):
        def fake_post(url, headers, payload, **kwargs):
            self.assertEqual(payload["max_tokens"], 256)
            self.assertEqual(payload["output_config"], {"effort": "low"})
            return {
                "model": "api-model",
                "content": [{"type": "text", "text": "A"}],
                "usage": {"input_tokens": 2, "output_tokens": 1},
                "stop_reason": "end_turn",
            }, 7

        configured = model(
            "anthropic", reasoning_effort="low", min_output_tokens=256
        )
        with patch.dict(os.environ, {"KEY": "secret"}), patch.object(providers, "_post_json", fake_post):
            response = providers.generate(configured, "s", "u", max_tokens=8)
        self.assertEqual(response.text, "A")

    def test_openrouter_can_disable_reasoning(self):
        def fake_post(url, headers, payload, **kwargs):
            self.assertEqual(
                payload["reasoning"], {"effort": "none", "exclude": True}
            )
            return {
                "model": "upstream/model",
                "choices": [{"message": {"content": "A"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1},
            }, 4

        configured = model("openrouter", reasoning_effort="none")
        with patch.dict(os.environ, {"KEY": "secret"}), patch.object(providers, "_post_json", fake_post):
            response = providers.generate(configured, "s", "u", max_tokens=8)
        self.assertEqual(response.text, "A")

    def test_chat_omits_seed_for_models_without_seed_support(self):
        def fake_post(url, headers, payload, **kwargs):
            self.assertNotIn("seed", payload)
            return {
                "model": "upstream/model",
                "choices": [{"message": {"content": "A"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1},
            }, 4

        configured = model("openrouter", supports_seed=False)
        with patch.dict(os.environ, {"KEY": "secret"}), patch.object(providers, "_post_json", fake_post):
            response = providers.generate(configured, "s", "u", max_tokens=8)
        self.assertEqual(response.text, "A")

    def test_chat_passes_model_repetition_penalty(self):
        def fake_post(url, headers, payload, **kwargs):
            self.assertEqual(payload["repetition_penalty"], 1.15)
            return {
                "model": "api-model",
                "choices": [{"message": {"content": "A"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1},
            }, 4

        configured = model("openai_compatible", repetition_penalty=1.15)
        with patch.object(providers, "_post_json", fake_post):
            response = providers.generate(configured, "s", "u", max_tokens=8)
        self.assertEqual(response.text, "A")

    def test_truncated_response_is_an_error(self):
        fake = (
            {
                "model": "upstream/model",
                "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 8},
            },
            4,
        )
        with patch.dict(os.environ, {"KEY": "secret"}), patch.object(providers, "_post_json", return_value=fake):
            with self.assertRaises(providers.ProviderError):
                providers.generate(model("openrouter"), "s", "u", max_tokens=8)


if __name__ == "__main__":
    unittest.main()
