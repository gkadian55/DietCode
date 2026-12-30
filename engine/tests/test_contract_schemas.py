import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator, ValidationError


CONTRACTS_DIR = Path(__file__).resolve().parents[2] / "contracts" / "v1"


def load_schema(name):
    return json.loads((CONTRACTS_DIR / name).read_text(encoding="utf-8"))


def validator(schema):
    return Draft202012Validator(
        schema,
        format_checker=Draft202012Validator.FORMAT_CHECKER,
    )


class ContractSchemaTests(unittest.TestCase):
    def test_all_contract_schemas_are_valid_json_schema(self):
        for path in sorted(CONTRACTS_DIR.glob("*.schema.json")):
            with self.subTest(schema=path.name):
                Draft202012Validator.check_schema(
                    json.loads(path.read_text(encoding="utf-8"))
                )

    def test_execution_request_rejects_deferred_repository_context(self):
        request = {
            "schema_version": "1.0",
            "run_id": "run-1",
            "mode": "hybrid",
            "graph": {
                "task-a": {
                    "prompt": "Implement the task",
                    "model": "gpt-4o-mini",
                    "depends_on": [],
                }
            },
        }
        request_validator = validator(load_schema("execution-request.schema.json"))
        request_validator.validate(request)

        with self.assertRaises(ValidationError):
            request_validator.validate(
                {**request, "repository_context": {"path": "private"}}
            )

    def test_cloud_task_request_rejects_unknown_credential_fields(self):
        request = {
            "schema_version": "1.0",
            "run_id": "run-1",
            "task_id": "task-a",
            "idempotency_key": "run-1:task-a:1",
            "model": "gpt-4o-mini",
            "prompt": "Implement the task",
        }
        request_validator = validator(load_schema("cloud-task-request.schema.json"))
        request_validator.validate(request)

        with self.assertRaises(ValidationError):
            request_validator.validate({**request, "api_key": "not-allowed"})

    def test_cloud_result_supports_completion_and_insufficient_credit_block(self):
        schema_validator = validator(load_schema("cloud-task-result.schema.json"))
        completed = {
            "schema_version": "1.0",
            "run_id": "run-1",
            "task_id": "task-a",
            "status": "completed",
            "execution_mode": "live",
            "text": "Done",
            "prompt_tokens": 4,
            "completion_tokens": 6,
            "total_tokens": 10,
            "model": "gpt-4o-mini",
            "routed_model": "openrouter/openai/gpt-4o-mini",
            "provider": "openrouter",
            "provider_request_id": "request-1",
            "error_category": None,
            "error": None,
            "ollama_failure": False,
            "billing": {
                "estimated_cost_usd": 0.001,
                "charged_cost_usd": 0.0008,
                "remaining_balance_usd": 2.0,
            },
        }
        schema_validator.validate(completed)

        blocked = {
            **completed,
            "status": "blocked",
            "execution_mode": "blocked",
            "text": "",
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "routed_model": None,
            "provider": None,
            "provider_request_id": None,
            "error_category": "insufficient_funds",
            "error": "Task blocked before provider call",
            "billing": {
                "estimated_cost_usd": 0.01,
                "charged_cost_usd": 0,
                "remaining_balance_usd": 0,
            },
        }
        schema_validator.validate(blocked)

    def test_task_result_rejects_secret_like_fields(self):
        task_result = {
            "status": "completed",
            "execution_mode": "live",
            "text": "Done",
            "prompt_tokens": 4,
            "completion_tokens": 6,
            "total_tokens": 10,
            "model": "gpt-4o-mini",
            "routed_model": "openrouter/openai/gpt-4o-mini",
            "provider": "openrouter",
            "provider_request_id": "request-1",
            "error_category": None,
            "error": None,
            "ollama_failure": False,
        }
        task_validator = validator(
            load_schema("execution-result.schema.json")["$defs"]["task_result"]
        )
        task_validator.validate(task_result)

        with self.assertRaises(ValidationError):
            task_validator.validate({**task_result, "api_key": "not-allowed"})

    def test_execution_result_accepts_terminal_run_payload(self):
        result = {
            "schema_version": "1.0",
            "run_id": "run-1",
            "status": "completed",
            "results": {
                "task-a": {
                    "status": "completed",
                    "execution_mode": "live",
                    "text": "Done",
                    "prompt_tokens": 4,
                    "completion_tokens": 6,
                    "total_tokens": 10,
                    "model": "gpt-4o-mini",
                    "routed_model": "openrouter/openai/gpt-4o-mini",
                    "provider": "openrouter",
                    "provider_request_id": "request-1",
                    "error_category": None,
                    "error": None,
                    "ollama_failure": False,
                }
            },
            "billing": {
                "estimated_cost_usd": 0.001,
                "charged_cost_usd": 0.0008,
                "remaining_balance_usd": 2.0,
            },
        }
        result_validator = validator(load_schema("execution-result.schema.json"))
        result_validator.validate(result)

    def test_model_catalog_allows_unknown_metrics_but_rejects_invalid_scores(self):
        catalog = {
            "schema_version": "1.0",
            "generated_at": "2026-12-27T12:00:00Z",
            "models": [
                {
                    "key": "gpt-4o-mini",
                    "provider": "openrouter",
                    "provider_model_id": "openai/gpt-4o-mini",
                    "local": False,
                    "available": True,
                    "context_window": None,
                    "pricing": {
                        "currency": "USD",
                        "input_usd_per_million": 0.15,
                        "output_usd_per_million": 0.6,
                        "cached_input_usd_per_million": None,
                        "batch_discount_fraction": None,
                    },
                    "capabilities": {"unit_testing": None},
                    "operational": {
                        "tokens_per_second": None,
                        "diff_reliability": None,
                    },
                    "observed_at": "2026-12-27T12:00:00Z",
                }
            ],
        }
        catalog_validator = validator(load_schema("model-catalog.schema.json"))
        catalog_validator.validate(catalog)

        invalid_catalog = {
            **catalog,
            "models": [
                {
                    **catalog["models"][0],
                    "capabilities": {"unit_testing": 1.2},
                }
            ],
        }
        with self.assertRaises(ValidationError):
            catalog_validator.validate(invalid_catalog)

    def test_each_sse_event_type_has_a_typed_payload(self):
        event_data = {
            "run.started": {"task_count": 1},
            "task.queued": {"depends_on": []},
            "task.started": {"model": "gpt-4o-mini"},
            "task.progress": {"message": "Working", "progress": 0.5},
            "task.completed": {
                "text": "Done",
                "prompt_tokens": 4,
                "completion_tokens": 6,
                "total_tokens": 10,
                "model": "gpt-4o-mini",
                "routed_model": "openrouter/openai/gpt-4o-mini",
                "provider": "openrouter",
            },
            "task.failed": {
                "error_category": "provider_error",
                "error": "Request failed",
            },
            "run.paused": {"reason": "low_credits"},
            "run.completed": {"completed_tasks": 1, "failed_tasks": 0},
            "run.failed": {
                "error_category": "internal_error",
                "error": "Run failed",
            },
        }
        event_validator = validator(load_schema("execution-event.schema.json"))

        for sequence, (event_type, data) in enumerate(event_data.items(), start=1):
            event = {
                "schema_version": "1.0",
                "sequence": sequence,
                "run_id": "run-1",
                "type": event_type,
                "occurred_at": "2026-12-27T12:00:00Z",
                "data": data,
            }
            if event_type.startswith("task."):
                event["task_id"] = "task-a"
            with self.subTest(event_type=event_type):
                event_validator.validate(event)
                with self.assertRaises(ValidationError):
                    event_validator.validate(
                        {**event, "data": {**data, "api_key": "not-allowed"}}
                    )


if __name__ == "__main__":
    unittest.main()
