import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from engine.executor import DAGExecutor, ExecutionSettings


def mock_response(text, prompt_tokens=12, completion_tokens=8, request_id="mock-request"):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        ),
        id=request_id,
    )


class ExecutorSettingsTests(unittest.TestCase):
    def test_selected_mode_uses_primary_model(self):
        settings = ExecutionSettings(
            mode="selected",
            primary_model="openai/gpt-4o",
            local_model="ollama/qwen2.5-coder:7b",
        )
        self.assertEqual(
            DAGExecutor._route_model("claude-3-5-sonnet", "write code", settings),
            "openai/gpt-4o",
        )

    def test_ollama_only_mode_uses_local_model(self):
        settings = ExecutionSettings(
            mode="ollama_only",
            primary_model="openai/gpt-4o",
            local_model="ollama/qwen2.5-coder:7b",
        )
        self.assertEqual(
            DAGExecutor._route_model("gpt-4o", "design architecture", settings),
            "ollama/qwen2.5-coder:7b",
        )

    def test_hybrid_mode_routes_routine_work_locally(self):
        settings = ExecutionSettings(
            mode="hybrid",
            primary_model="gemini-3-8-flash",
            local_model="ollama/qwen2.5-coder:7b",
        )
        with patch.object(DAGExecutor, "_is_ollama_online", return_value=True):
            self.assertEqual(
                DAGExecutor._route_model("gpt-4o", "write unit tests and documentation", settings),
                "ollama/qwen2.5-coder:7b",
            )

    def test_parent_context_is_compacted_and_deduplicated(self):
        result = {"status": "completed", "text": "abcdef" * 20}
        messages = DAGExecutor._build_messages(
            "continue the task",
            [result, result],
            max_context_chars=30,
        )
        content = messages[0]["content"]
        self.assertEqual(content.count("Parent task"), 1)
        self.assertIn("[compacted", content)
        self.assertIn("Current task:\ncontinue the task", content)

    def test_fallback_disabled_returns_failure(self):
        graph = {
            "task": {
                "prompt": "write a test",
                "model": "ollama/qwen2.5-coder:7b",
                "depends_on": [],
            }
        }
        executor = DAGExecutor(
            settings=ExecutionSettings(
                mode="ollama_only",
                allow_fallback=False,
                request_timeout=1,
            )
        )
        with patch.object(DAGExecutor, "_has_credentials_for", return_value=False):
            results = asyncio.run(executor.execute(graph))
        self.assertEqual(results["task"]["status"], "failed")
        self.assertIn("Ollama offline", results["task"]["error"])

    def test_provider_errors_are_categorized(self):
        cases = {
            "HTTP 429 quota exceeded": "quota_exceeded",
            "invalid api key": "invalid_credentials",
            "request timed out": "timeout",
            "model not found": "model_unavailable",
            "Ollama connection refused": "ollama_offline",
        }
        for message, category in cases.items():
            with self.subTest(message=message):
                self.assertEqual(DAGExecutor._classify_error(message), category)

    def test_ollama_failure_is_not_silently_simulated(self):
        graph = {
            "task": {
                "prompt": "write documentation",
                "model": "ollama/qwen2.5-coder:7b",
                "depends_on": [],
            }
        }
        executor = DAGExecutor(
            settings=ExecutionSettings(
                mode="ollama_only",
                allow_fallback=True,
                request_timeout=1,
            )
        )
        with patch.object(DAGExecutor, "_has_credentials_for", return_value=False):
            results = asyncio.run(executor.execute(graph))
        result = results["task"]
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["ollama_failure"])
        self.assertEqual(result["provider"], "ollama")
        self.assertEqual(result["execution_mode"], "failed")

    def test_child_waits_for_parent_and_receives_parent_output(self):
        graph = {
            "design": {
                "prompt": "Design the API",
                "model": "ollama/qwen2.5-coder:7b",
                "depends_on": [],
            },
            "implementation": {
                "prompt": "Implement the API from its design",
                "model": "ollama/qwen2.5-coder:7b",
                "depends_on": ["design"],
            },
        }
        parent_response_returned = False
        captured_child_messages = []
        provider_models = []

        async def mock_acompletion(*, model, messages, **_kwargs):
            nonlocal parent_response_returned
            provider_models.append(model)
            content = messages[0]["content"]
            if "Design the API" in content:
                parent_response_returned = True
                return mock_response("Parent API design")

            captured_child_messages.append(content)
            self.assertTrue(parent_response_returned)
            return mock_response("Implementation output")

        executor = DAGExecutor(
            max_retries=0,
            settings=ExecutionSettings(
                mode="ollama_only",
                allow_fallback=False,
                max_retries=0,
            )
        )
        with (
            patch.object(DAGExecutor, "_has_credentials_for", return_value=True),
            patch("engine.executor.litellm.acompletion", new=mock_acompletion),
        ):
            results = asyncio.run(executor.execute(graph))

        self.assertEqual(results["design"]["status"], "completed")
        self.assertEqual(results["implementation"]["status"], "completed")
        self.assertIn("Parent API design", captured_child_messages[0])
        self.assertTrue(all(model == "ollama/qwen2.5-coder:7b" for model in provider_models))

    def test_provider_failure_does_not_abort_independent_tasks(self):
        graph = {
            "will_fail": {
                "prompt": "This task fails",
                "model": "ollama/qwen2.5-coder:7b",
                "depends_on": [],
            },
            "independent": {
                "prompt": "This task succeeds independently",
                "model": "ollama/qwen2.5-coder:7b",
                "depends_on": [],
            },
        }

        async def mock_acompletion(*, messages, **_kwargs):
            if "This task fails" in messages[0]["content"]:
                raise RuntimeError("mock provider failure")
            return mock_response("Independent result")

        executor = DAGExecutor(
            max_retries=0,
            settings=ExecutionSettings(
                mode="ollama_only",
                allow_fallback=False,
                max_retries=0,
            )
        )
        with (
            patch.object(DAGExecutor, "_has_credentials_for", return_value=True),
            patch("engine.executor.litellm.acompletion", new=mock_acompletion),
        ):
            results = asyncio.run(executor.execute(graph))

        self.assertEqual(results["will_fail"]["status"], "failed")
        self.assertIn("mock provider failure", results["will_fail"]["error"])
        self.assertEqual(results["independent"]["status"], "completed")
        self.assertEqual(results["independent"]["text"], "Independent result")

    def test_retryable_provider_error_retries_with_exponential_backoff(self):
        provider_call_count = 0

        async def mock_acompletion(**_kwargs):
            nonlocal provider_call_count
            provider_call_count += 1
            if provider_call_count == 1:
                raise RuntimeError("temporary upstream 503")
            return mock_response("Recovered result")

        graph = {
            "task": {
                "prompt": "Retry this task",
                "model": "ollama/qwen2.5-coder:7b",
                "depends_on": [],
            }
        }
        executor = DAGExecutor(
            max_retries=2,
            settings=ExecutionSettings(
                mode="ollama_only",
                allow_fallback=False,
                max_retries=2,
            )
        )
        mocked_sleep = AsyncMock()
        with (
            patch.object(DAGExecutor, "_has_credentials_for", return_value=True),
            patch("engine.executor.litellm.acompletion", new=mock_acompletion),
            patch("engine.executor.asyncio.sleep", new=mocked_sleep),
        ):
            results = asyncio.run(executor.execute(graph))

        self.assertEqual(provider_call_count, 2)
        self.assertEqual(mocked_sleep.await_args_list, [call(2.0)])
        self.assertEqual(results["task"]["status"], "completed")
        self.assertEqual(results["task"]["text"], "Recovered result")

    def test_exhausted_retries_return_task_failure(self):
        mock_provider = AsyncMock(side_effect=RuntimeError("temporary upstream 503"))
        graph = {
            "task": {
                "prompt": "Always failing task",
                "model": "ollama/qwen2.5-coder:7b",
                "depends_on": [],
            }
        }
        executor = DAGExecutor(
            max_retries=2,
            settings=ExecutionSettings(
                mode="ollama_only",
                allow_fallback=False,
                max_retries=2,
            )
        )
        mocked_sleep = AsyncMock()
        with (
            patch.object(DAGExecutor, "_has_credentials_for", return_value=True),
            patch("engine.executor.litellm.acompletion", new=mock_provider),
            patch("engine.executor.asyncio.sleep", new=mocked_sleep),
        ):
            results = asyncio.run(executor.execute(graph))

        self.assertEqual(mock_provider.await_count, 3)
        self.assertEqual(mocked_sleep.await_args_list, [call(2.0), call(4.0)])
        self.assertEqual(results["task"]["status"], "failed")
        self.assertIn("temporary upstream 503", results["task"]["error"])

    def test_live_response_tracks_text_tokens_provider_and_request_id(self):
        graph = {
            "task": {
                "prompt": "Track this response",
                "model": "ollama/qwen2.5-coder:7b",
                "depends_on": [],
            }
        }

        async def mock_acompletion(**_kwargs):
            return mock_response(
                "Tracked output",
                prompt_tokens=17,
                completion_tokens=9,
                request_id="ollama-test-123",
            )

        executor = DAGExecutor(
            max_retries=2,
            settings=ExecutionSettings(
                mode="ollama_only",
                allow_fallback=False,
                max_retries=0,
            )
        )
        with (
            patch.object(DAGExecutor, "_has_credentials_for", return_value=True),
            patch("engine.executor.litellm.acompletion", new=mock_acompletion),
        ):
            results = asyncio.run(executor.execute(graph))

        result = results["task"]
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["text"], "Tracked output")
        self.assertEqual(result["prompt_tokens"], 17)
        self.assertEqual(result["completion_tokens"], 9)
        self.assertEqual(result["total_tokens"], 26)
        self.assertEqual(result["provider"], "ollama")
        self.assertEqual(result["provider_request_id"], "ollama-test-123")


if __name__ == "__main__":
    unittest.main()
