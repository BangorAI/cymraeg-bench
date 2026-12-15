import tempfile
import io
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from aisteddfod_benchmarks.config import ModelConfig, SuiteConfig
from aisteddfod_benchmarks.datasets import Case
from aisteddfod_benchmarks.providers import ProviderResponse
from aisteddfod_benchmarks.runner import _RateLimiter, run_evaluation


class RunnerTests(unittest.TestCase):
    def test_lite_attempt_limit(self):
        limiter = _RateLimiter(9, lite=True)
        with patch("aisteddfod_benchmarks.runner.time.monotonic", return_value=0), patch("aisteddfod_benchmarks.runner.time.sleep"):
            for _ in range(199):
                limiter.acquire()
            with self.assertRaises(RuntimeError):
                limiter.acquire()
        self.assertEqual(limiter.attempts, 199)

    def test_parallel_rpm_limits_http_attempts_including_retries(self):
        model = ModelConfig("m", "Model", "openai_compatible", "m", "UNUSED", "http://localhost/v1")
        suite = SuiteConfig("suite", "Suite", "local", "test", "exact", 4, "objective")
        cases = [Case(str(i), "system", "user", "Y") for i in range(4)]
        starts = []

        def send(request, *, timeout):
            starts.append(time.monotonic())
            if len(starts) == 1:
                raise urllib.error.HTTPError(request.full_url, 429, "limit", {"Retry-After": "0"}, io.BytesIO(b"{}"))
            return io.BytesIO(b'{"choices":[{"message":{"content":"Y"},"finish_reason":"stop"}]}')

        with tempfile.TemporaryDirectory() as directory:
            with (patch("aisteddfod_benchmarks.runner.load_cases", return_value=cases),
                  patch("aisteddfod_benchmarks.providers.urllib.request.build_opener") as opener,
                  patch("aisteddfod_benchmarks.providers.random.random", return_value=0)):
                opener.return_value.open.side_effect = send
                _, _, completed, errors = run_evaluation(
                    models=[model], suites=[suite], root=Path(directory),
                    techiaith_revision="rev", workers=4, rpm=1200,
                )
        self.assertEqual((completed, errors), (4, 0))
        self.assertEqual(len(starts), 5)
        self.assertTrue(all(later - earlier >= 0.045 for earlier, later in zip(starts, starts[1:])))

    def test_parallel_workers_write_checkpoints_in_main_thread(self):
        models = [
            ModelConfig(
                f"m{i}", f"Model {i}", "openai_compatible", f"model-{i}",
                "UNUSED", "http://localhost/v1",
            )
            for i in range(2)
        ]
        suite = SuiteConfig(
            "suite", "Suite", "local", "test", "exact", 1, "objective"
        )
        case = Case("case", "system", "user", "Y")

        def fake_generate(model, system, user, *, max_tokens):
            return ProviderResponse(
                "Y", model.api_model, 2, 1, 0.001, 5, "stop", {}
            )

        with tempfile.TemporaryDirectory() as directory:
            with patch(
                "aisteddfod_benchmarks.runner.load_cases", return_value=[case]
            ), patch(
                "aisteddfod_benchmarks.runner.generate", side_effect=fake_generate
            ):
                _, database, completed, errors = run_evaluation(
                    models=models,
                    suites=[suite],
                    root=Path(directory),
                    techiaith_revision="revision",
                    run_id="parallel",
                    workers=2,
                )

            self.assertEqual((completed, errors), (2, 0))
            self.assertTrue(database.exists())

    def test_rpm_spaces_requests_per_model(self):
        models = [
            ModelConfig("m1", "Model 1", "openai_compatible", "m1", "UNUSED", "http://localhost/v1"),
            ModelConfig("m2", "Model 2", "openai_compatible", "m2", "UNUSED", "http://localhost/v1"),
        ]
        suite = SuiteConfig("suite", "Suite", "local", "test", "exact", 2, "objective")
        cases = [Case("c1", "s", "u1", "Y"), Case("c2", "s", "u2", "Y")]

        def fake_generate(model, system, user, *, max_tokens, before_request=None):
            if before_request:
                before_request()
            return ProviderResponse("Y", model.api_model, 2, 1, 0.0, 5, "stop", {})

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch("aisteddfod_benchmarks.runner.load_cases", return_value=cases),
                patch("aisteddfod_benchmarks.runner.generate", side_effect=fake_generate),
                patch("aisteddfod_benchmarks.runner.time.monotonic", return_value=100.0),
                patch("aisteddfod_benchmarks.runner.time.sleep") as sleep,
            ):
                _, _, completed, errors = run_evaluation(
                    models=models,
                    suites=[suite],
                    root=Path(directory),
                    techiaith_revision="rev",
                    run_id="rpm-test",
                    workers=1,
                    rpm=10.0,
                )
        self.assertEqual((completed, errors), (4, 0))
        # Each of the 2 models has 2 calls -> 1 sleep of 6.0s per model (2 total).
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [6.0, 6.0])

    def test_non_positive_rpm_raises_value_error(self):
        model = ModelConfig("m1", "Model 1", "openai_compatible", "m1", "UNUSED", "http://localhost/v1")
        suite = SuiteConfig("suite", "Suite", "local", "test", "exact", 1, "objective")
        with tempfile.TemporaryDirectory() as directory:
            for bad_rpm in (0.0, -5.0, float("nan"), float("inf")):
                with self.subTest(rpm=bad_rpm):
                    with self.assertRaises(ValueError):
                        run_evaluation(
                            models=[model], suites=[suite], root=Path(directory),
                            techiaith_revision="rev", run_id="bad-rpm", rpm=bad_rpm,
                        )


if __name__ == "__main__":
    unittest.main()
