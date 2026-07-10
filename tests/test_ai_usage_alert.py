from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import urllib.parse


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "bedrock-customer-usage" / "scripts" / "ai_usage_alert.py"


def load_module():
    if not SCRIPT_PATH.is_file():
        raise AssertionError(f"missing script: {SCRIPT_PATH}")
    spec = importlib.util.spec_from_file_location("ai_usage_alert", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise AssertionError("could not load ai_usage_alert module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AnthropicCollectorTests(unittest.TestCase):
    def test_cost_is_converted_from_cents_and_all_pages_are_aggregated(self):
        module = load_module()
        calls: list[str] = []

        def fake_get(url: str, headers: dict[str, str]) -> dict:
            calls.append(url)
            self.assertEqual(headers["x-api-key"], "admin-key")
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            page = query.get("page", [""])[0]
            if "/workspaces" in url:
                return {
                    "data": [
                        {"id": "wrk-1", "name": "Production"},
                        {"id": "wrk-2", "name": "Development"},
                    ],
                    "has_more": False,
                    "last_id": "wrk-2",
                }
            if "/api_keys" in url:
                return {
                    "data": [
                        {"id": "key-1", "name": "Production Key"},
                        {"id": "key-2", "name": "Priority Key"},
                        {"id": "key-default", "name": "Default Key"},
                    ],
                    "has_more": False,
                    "last_id": "key-default",
                }
            if "/cost_report" in url:
                if not page:
                    return {
                        "data": [
                            {
                                "starting_at": "2026-07-01T00:00:00Z",
                                "ending_at": "2026-07-02T00:00:00Z",
                                "results": [
                                    {
                                        "amount": "123.45",
                                        "currency": "USD",
                                        "workspace_id": "wrk-1",
                                        "model": "claude-opus",
                                        "cost_type": "tokens",
                                    },
                                    {
                                        "amount": "100",
                                        "currency": "USD",
                                        "workspace_id": "wrk-1",
                                        "model": None,
                                        "cost_type": "web_search",
                                    },
                                    {
                                        "amount": "25",
                                        "currency": "USD",
                                        "workspace_id": None,
                                        "model": "claude-haiku",
                                        "cost_type": "tokens",
                                    },
                                ],
                            }
                        ],
                        "has_more": True,
                        "next_page": "cost-next",
                    }
                self.assertEqual(page, "cost-next")
                return {
                    "data": [
                        {
                            "starting_at": "2026-07-02T00:00:00Z",
                            "ending_at": "2026-07-03T00:00:00Z",
                            "results": [
                                {
                                    "amount": "50",
                                    "currency": "USD",
                                    "workspace_id": "wrk-2",
                                    "model": "claude-sonnet",
                                    "cost_type": "tokens",
                                }
                            ],
                        }
                    ],
                    "has_more": False,
                    "next_page": None,
                }

            if not page:
                return {
                    "data": [
                        {
                            "starting_at": "2026-07-01T00:00:00Z",
                            "ending_at": "2026-07-02T00:00:00Z",
                            "results": [
                                {
                                    "uncached_input_tokens": 1000,
                                    "cache_creation": {
                                        "ephemeral_5m_input_tokens": 200,
                                        "ephemeral_1h_input_tokens": 50,
                                    },
                                    "cache_read_input_tokens": 300,
                                    "output_tokens": 400,
                                    "workspace_id": "wrk-1",
                                    "api_key_id": "key-1",
                                    "model": "claude-opus",
                                    "service_tier": "standard",
                                },
                                {
                                    "uncached_input_tokens": 10,
                                    "cache_creation": {},
                                    "cache_read_input_tokens": 0,
                                    "output_tokens": 5,
                                    "workspace_id": None,
                                    "api_key_id": "key-default",
                                    "model": "claude-haiku",
                                    "service_tier": "standard",
                                }
                            ],
                        }
                    ],
                    "has_more": True,
                    "next_page": "usage-next",
                }
            self.assertEqual(page, "usage-next")
            return {
                "data": [
                    {
                        "starting_at": "2026-07-02T00:00:00Z",
                        "ending_at": "2026-07-03T00:00:00Z",
                        "results": [
                            {
                                "uncached_input_tokens": 200,
                                "cache_creation": {},
                                "cache_read_input_tokens": 25,
                                "output_tokens": 50,
                                "workspace_id": "wrk-2",
                                "api_key_id": "key-2",
                                "model": "claude-sonnet",
                                "service_tier": "priority",
                            }
                        ],
                    }
                ],
                "has_more": False,
                "next_page": None,
            }

        snapshot = module.collect_anthropic(
            admin_key="admin-key",
            period_start="2026-07-01T00:00:00Z",
            period_end="2026-07-11T00:00:00Z",
            http_get_json=fake_get,
        )

        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["mtd_cost_usd"], 2.9845)
        self.assertEqual(snapshot["usage"]["input_tokens"], 1785)
        self.assertEqual(snapshot["usage"]["output_tokens"], 455)
        self.assertTrue(snapshot["usage"]["priority_tier_detected"])
        self.assertEqual(snapshot["top_models"][0]["model"], "claude-opus")
        self.assertEqual(snapshot["top_workspaces"][0]["workspace_name"], "Production")
        self.assertTrue(
            any(
                item["workspace_name"] == "Default Workspace"
                and item["workspace_id"] is None
                for item in snapshot["top_workspaces"]
            )
        )
        self.assertEqual(snapshot["top_api_keys"][0]["api_key_name"], "Production Key")
        self.assertEqual(snapshot["top_api_keys"][0]["total_tokens"], 1950)
        self.assertEqual(len(calls), 6)
        self.assertTrue(any("page=cost-next" in url for url in calls))
        self.assertTrue(any("page=usage-next" in url for url in calls))
        usage_url = next(url for url in calls if "/usage_report/messages" in url and "page=" not in url)
        usage_query = urllib.parse.parse_qs(urllib.parse.urlsplit(usage_url).query)
        self.assertIn("api_key_id", usage_query["group_by[]"])

    def test_metadata_access_denied_keeps_usage_and_cost_available(self):
        module = load_module()

        def fake_get(url: str, headers: dict[str, str]) -> dict:
            if "/workspaces" in url or "/api_keys" in url:
                raise RuntimeError("HTTP 403: forbidden")
            if "/cost_report" in url:
                return {
                    "data": [
                        {
                            "results": [
                                {
                                    "amount": "100",
                                    "currency": "USD",
                                    "workspace_id": "wrk-restricted",
                                }
                            ]
                        }
                    ],
                    "has_more": False,
                }
            return {
                "data": [
                    {
                        "results": [
                            {
                                "uncached_input_tokens": 10,
                                "output_tokens": 5,
                                "workspace_id": "wrk-restricted",
                                "api_key_id": "key-restricted",
                                "model": "claude-opus",
                                "service_tier": "standard",
                            }
                        ]
                    }
                ],
                "has_more": False,
            }

        snapshot = module.collect_anthropic(
            admin_key="admin-key",
            period_start="2026-07-01T00:00:00Z",
            period_end="2026-07-11T00:00:00Z",
            http_get_json=fake_get,
        )

        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["mtd_cost_usd"], 1.0)
        self.assertEqual(snapshot["top_workspaces"][0]["workspace_name"], "wrk-restricted")
        self.assertEqual(snapshot["top_api_keys"][0]["api_key_name"], "key-restricted")
        self.assertEqual(snapshot["top_api_keys"][0]["workspace_name"], "wrk-restricted")
        self.assertEqual(len(snapshot["warnings"]), 2)


class BedrockCollectorTests(unittest.TestCase):
    def test_budget_and_iam_credentials_are_collected_without_secret_ids(self):
        module = load_module()

        def fake_aws(args: list[str], env: dict[str, str] | None = None) -> dict:
            operation = tuple(args[:2])
            if operation == ("budgets", "describe-budget"):
                return {
                    "Budget": {
                        "BudgetName": "FRAI Bedrock monthly $30000 alert",
                        "BudgetLimit": {"Amount": "30000", "Unit": "USD"},
                        "CalculatedSpend": {
                            "ActualSpend": {"Amount": "78021.064", "Unit": "USD"},
                            "ForecastedSpend": {"Amount": "81000", "Unit": "USD"},
                        },
                    }
                }
            if operation == ("budgets", "describe-notifications-for-budget"):
                return {
                    "Notifications": [
                        {
                            "NotificationType": "ACTUAL",
                            "ComparisonOperator": "GREATER_THAN",
                            "Threshold": 250,
                            "NotificationState": "ALARM",
                        }
                    ]
                }
            if operation == ("iam", "list-users"):
                return {"Users": [{"UserName": "frai-a"}, {"UserName": "frai-b"}]}
            if operation == ("iam", "list-access-keys"):
                user = args[args.index("--user-name") + 1]
                status = "Active" if user == "frai-a" else "Inactive"
                return {
                    "AccessKeyMetadata": [
                        {"AccessKeyId": f"SECRET-{user}", "Status": status}
                    ]
                }
            if operation == ("iam", "list-service-specific-credentials"):
                user = args[args.index("--user-name") + 1]
                if user == "frai-a":
                    return {
                        "ServiceSpecificCredentials": [
                            {
                                "ServiceSpecificCredentialId": "SECRET-BEARER",
                                "Status": "Active",
                            }
                        ]
                    }
                return {"ServiceSpecificCredentials": []}
            if operation == ("iam", "list-user-tags"):
                return {"Tags": [{"Key": "customer", "Value": "frai"}]}
            raise AssertionError(f"unexpected AWS call: {args}")

        snapshot = module.collect_bedrock(
            account_id="038462749641",
            budget_name="FRAI Bedrock monthly $30000 alert",
            customer_path="/bedrock-customers/frai/",
            region="ap-southeast-1",
            aws_json=fake_aws,
        )

        self.assertEqual(snapshot["mtd_cost_usd"], 78021.064)
        self.assertEqual(snapshot["budget"]["percent_used"], 260.07)
        self.assertEqual(snapshot["iam"]["users"], 2)
        self.assertEqual(snapshot["iam"]["credentials_total"], 3)
        self.assertEqual(snapshot["iam"]["credentials_active"], 2)
        self.assertNotIn("SECRET", json.dumps(snapshot))
        self.assertEqual(snapshot["notifications"][0]["state"], "ALARM")

    def test_bearer_inventory_access_denied_is_reported_once(self):
        module = load_module()
        bearer_calls = 0

        def fake_aws(args: list[str], env: dict[str, str] | None = None) -> dict:
            nonlocal bearer_calls
            operation = tuple(args[:2])
            if operation == ("budgets", "describe-budget"):
                return {
                    "Budget": {
                        "BudgetName": "budget",
                        "BudgetLimit": {"Amount": "100", "Unit": "USD"},
                        "CalculatedSpend": {
                            "ActualSpend": {"Amount": "10", "Unit": "USD"}
                        },
                    }
                }
            if operation == ("budgets", "describe-notifications-for-budget"):
                return {"Notifications": []}
            if operation == ("iam", "list-users"):
                return {"Users": [{"UserName": "user-a"}, {"UserName": "user-b"}]}
            if operation == ("iam", "list-user-tags"):
                return {"Tags": []}
            if operation == ("iam", "list-access-keys"):
                return {"AccessKeyMetadata": []}
            if operation == ("iam", "list-service-specific-credentials"):
                bearer_calls += 1
                raise RuntimeError("AccessDenied")
            raise AssertionError(f"unexpected AWS call: {args}")

        snapshot = module.collect_bedrock(
            account_id="123",
            budget_name="budget",
            customer_path="/customers/",
            region="us-east-1",
            aws_json=fake_aws,
        )

        self.assertEqual(bearer_calls, 1)
        self.assertEqual(
            snapshot["warnings"],
            ["Bedrock bearer credential inventory unavailable: AccessDenied"],
        )


class ReportAndSlackTests(unittest.TestCase):
    def test_report_combines_available_costs_and_builds_two_provider_sections(self):
        module = load_module()
        bedrock = {
            "provider": "aws_bedrock",
            "available": True,
            "mtd_cost_usd": 300.0,
            "budget": {"limit_usd": 1000.0, "percent_used": 30.0},
            "notifications": [],
            "iam": {"users": 2, "credentials_total": 2, "credentials_active": 2},
            "warnings": [],
        }
        anthropic = {
            "provider": "anthropic",
            "available": True,
            "mtd_cost_usd": 12.5,
            "budget": {"limit_usd": 100.0, "percent_used": 12.5},
            "usage": {
                "input_tokens": 1200,
                "output_tokens": 300,
                "cache_read_input_tokens": 200,
                "priority_tier_detected": False,
            },
            "top_models": [{"model": "claude-opus", "total_tokens": 1500, "cost_usd": 12.5}],
            "top_workspaces": [
                {
                    "workspace_id": "wrk-1",
                    "workspace_name": "Production",
                    "total_tokens": 1500,
                    "cost_usd": 12.5,
                }
            ],
            "top_api_keys": [
                {
                    "api_key_id": "key-1",
                    "api_key_name": "Production Key",
                    "total_tokens": 1500,
                }
            ],
            "warnings": [],
        }

        report = module.build_report(
            bedrock,
            anthropic,
            generated_at="2026-07-10T03:00:00Z",
            period_start="2026-07-01T00:00:00Z",
            period_end="2026-07-11T00:00:00Z",
        )
        blocks = module.build_slack_blocks(report)
        rendered = json.dumps(blocks)

        self.assertEqual(report["combined_mtd_cost_usd"], 312.5)
        self.assertEqual(report["status"], "healthy")
        self.assertIn("AWS Bedrock", rendered)
        self.assertIn("Anthropic Direct API", rendered)
        self.assertIn("IAM users", rendered)
        self.assertIn("Top workspaces", rendered)
        self.assertIn("Production", rendered)
        self.assertIn("Top API keys by usage", rendered)
        self.assertIn("Production Key", rendered)

    def test_unavailable_source_is_an_alert_and_never_counted_as_zero(self):
        module = load_module()
        bedrock = {
            "provider": "aws_bedrock",
            "available": True,
            "mtd_cost_usd": 10.0,
            "budget": {"limit_usd": 1000.0, "percent_used": 1.0},
            "notifications": [],
            "iam": {"users": 1, "credentials_total": 1, "credentials_active": 1},
            "warnings": [],
        }
        anthropic = module.unavailable_snapshot("anthropic", "request timed out")

        report = module.build_report(
            bedrock,
            anthropic,
            generated_at="2026-07-10T03:00:00Z",
            period_start="2026-07-01T00:00:00Z",
            period_end="2026-07-11T00:00:00Z",
        )

        self.assertEqual(report["status"], "alert")
        self.assertIsNone(report["combined_mtd_cost_usd"])
        self.assertTrue(any("Anthropic" in warning for warning in report["warnings"]))
        self.assertEqual(
            module.build_slack_text(report),
            "AI Usage Alert: alert · AWS Bedrock $10.00 · Anthropic Direct API unavailable",
        )

    def test_slack_sender_requires_bot_token_and_resolves_channel_name(self):
        module = load_module()
        with self.assertRaisesRegex(ValueError, "bot token"):
            module.send_slack_message(
                token="xoxp-user-token",
                channel="finops",
                text="fallback",
                blocks=[],
                http_get_json=lambda *_: {},
                http_post_json=lambda *_: {},
            )

        get_calls: list[str] = []
        post_calls: list[tuple[str, dict]] = []

        def fake_get(url: str, headers: dict[str, str]) -> dict:
            get_calls.append(url)
            return {
                "ok": True,
                "channels": [{"id": "C123", "name": "finops"}],
                "response_metadata": {"next_cursor": ""},
            }

        def fake_post(url: str, headers: dict[str, str], payload: dict) -> dict:
            post_calls.append((url, payload))
            return {"ok": True, "ts": "123.456"}

        result = module.send_slack_message(
            token="xoxb-bot-token",
            channel="#finops",
            text="fallback",
            blocks=[{"type": "divider"}],
            http_get_json=fake_get,
            http_post_json=fake_post,
        )

        self.assertEqual(result["ts"], "123.456")
        self.assertTrue(get_calls)
        self.assertEqual(post_calls[0][1]["channel"], "C123")


class ConfigTests(unittest.TestCase):
    def test_env_file_parser_reads_exported_values_without_executing_shell(self):
        module = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.env"
            path.write_text(
                "export BEDROCK_USAGE_AWS_REGION=ap-southeast-1\n"
                "export BEDROCK_USAGE_BUDGET_NAME='FRAI Bedrock monthly $30000 alert'\n"
                "# ignored\n",
                encoding="utf-8",
            )
            values = module.read_env_file(path)

        self.assertEqual(values["BEDROCK_USAGE_AWS_REGION"], "ap-southeast-1")
        self.assertEqual(
            values["BEDROCK_USAGE_BUDGET_NAME"],
            "FRAI Bedrock monthly $30000 alert",
        )


if __name__ == "__main__":
    unittest.main()
