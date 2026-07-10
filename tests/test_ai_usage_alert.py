from __future__ import annotations

import importlib.util
import datetime as dt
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
    def test_workspace_daily_cost_is_aggregated_with_customer_bearer_token(self):
        module = load_module()
        calls: list[str] = []

        def fake_get(url: str, headers: dict[str, str]) -> dict:
            calls.append(url)
            self.assertEqual(headers["Authorization"], "Bearer customer-token")
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            self.assertEqual(query["startDate"], ["2026-07-01"])
            self.assertEqual(query["endDate"], ["2026-07-09"])
            return {
                "start_date": "2026-07-01",
                "end_date": "2026-07-09",
                "complete": True,
                "data_complete_through": "2026-07-09",
                "missing_dates": [],
                "workspaces": [
                    {
                        "date": "2026-07-01",
                        "workspace_id": "wrk-1",
                        "workspace_name": "Production",
                        "api_key_count": 2,
                        "active_api_key_count": 2,
                        "cost": {
                            "availability": "live",
                            "cost_usd": 12.345678,
                            "currency": "USD",
                            "source": "daily_snapshot_rollup",
                        },
                    },
                    {
                        "date": "2026-07-02",
                        "workspace_id": "wrk-1",
                        "workspace_name": "Production",
                        "api_key_count": 3,
                        "active_api_key_count": 2,
                        "cost": {
                            "availability": "live",
                            "cost_usd": 7.654322,
                            "currency": "USD",
                            "source": "daily_snapshot_rollup",
                        },
                    },
                    {
                        "date": "2026-07-01",
                        "workspace_id": "wrk-2",
                        "workspace_name": "Development",
                        "api_key_count": 1,
                        "active_api_key_count": 1,
                        "cost": {
                            "availability": "live",
                            "cost_usd": 2.5,
                            "currency": "USD",
                            "source": "daily_snapshot_rollup",
                        },
                    },
                ],
            }

        snapshot = module.collect_anthropic(
            customer_token="customer-token",
            period_start="2026-07-01",
            period_end="2026-07-09",
            http_get_json=fake_get,
        )

        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["mtd_cost_usd"], 22.5)
        self.assertEqual(snapshot["top_workspaces"][0]["workspace_name"], "Production")
        self.assertEqual(snapshot["top_workspaces"][0]["cost_usd"], 20.0)
        self.assertEqual(snapshot["top_workspaces"][0]["available_days"], 2)
        self.assertEqual(snapshot["workspace_count"], 2)
        self.assertTrue(snapshot["data_complete"])
        self.assertEqual(snapshot["data_complete_through"], "2026-07-09")
        self.assertEqual(len(calls), 1)
        self.assertIn("/v1/analytics/workspace-usage/daily", calls[0])

    def test_incomplete_workspace_snapshot_warns_and_triggers_alert(self):
        module = load_module()

        def fake_get(url: str, headers: dict[str, str]) -> dict:
            return {
                "start_date": "2026-07-01",
                "end_date": "2026-07-09",
                "complete": False,
                "data_complete_through": "2026-07-07",
                "missing_dates": ["2026-07-08"],
                "workspaces": [
                    {
                        "date": "2026-07-07",
                        "workspace_id": "wrk-1",
                        "workspace_name": "Production",
                        "cost": {
                            "availability": "live",
                            "cost_usd": 5.0,
                            "currency": "USD",
                            "source": "daily_snapshot_rollup",
                        },
                    },
                    {
                        "date": "2026-07-09",
                        "workspace_id": "wrk-1",
                        "workspace_name": "Production",
                        "cost": {
                            "availability": "unavailable",
                            "cost_usd": None,
                            "currency": "USD",
                            "source": "daily_snapshot_rollup",
                            "unavailable_reason": "snapshot_pending",
                        },
                    },
                ],
            }

        snapshot = module.collect_anthropic(
            customer_token="customer-token",
            period_start="2026-07-01",
            period_end="2026-07-09",
            http_get_json=fake_get,
        )

        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["mtd_cost_usd"], 5.0)
        self.assertFalse(snapshot["data_complete"])
        self.assertEqual(snapshot["top_workspaces"][0]["unavailable_days"], 1)
        self.assertTrue(
            any("2026-07-08" in warning for warning in snapshot["warnings"])
        )
        bedrock = {
            "provider": "aws_bedrock",
            "available": True,
            "mtd_cost_usd": 10.0,
            "budget": {},
            "notifications": [],
            "warnings": [],
        }
        report = module.build_report(
            bedrock,
            snapshot,
            generated_at="2026-07-10T03:00:00Z",
            period_start="2026-07-01",
            period_end="2026-07-09",
        )
        self.assertEqual(report["status"], "alert")
        self.assertIsNone(report["combined_mtd_cost_usd"])

    def test_period_uses_complete_utc_days(self):
        module = load_module()
        start, end = module._period(
            dt.datetime(2026, 7, 10, 23, 30, tzinfo=dt.timezone.utc)
        )
        self.assertEqual((start, end), ("2026-07-01", "2026-07-09"))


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
            "label": "Anthropic Workspace Cost",
            "available": True,
            "mtd_cost_usd": 12.5,
            "data_complete": True,
            "data_complete_through": "2026-07-09",
            "workspace_count": 1,
            "budget": {"limit_usd": 100.0, "percent_used": 12.5},
            "top_workspaces": [
                {
                    "workspace_id": "wrk-1",
                    "workspace_name": "Production",
                    "cost_usd": 12.5,
                    "available_days": 9,
                    "unavailable_days": 0,
                }
            ],
            "warnings": [],
        }

        report = module.build_report(
            bedrock,
            anthropic,
            generated_at="2026-07-10T03:00:00Z",
            period_start="2026-07-01",
            period_end="2026-07-09",
        )
        blocks = module.build_slack_blocks(report)
        rendered = json.dumps(blocks)

        self.assertEqual(report["combined_mtd_cost_usd"], 312.5)
        self.assertEqual(report["status"], "healthy")
        self.assertIn("AWS Bedrock", rendered)
        self.assertIn("Anthropic Workspace Cost", rendered)
        self.assertIn("IAM users", rendered)
        self.assertIn("Top workspaces", rendered)
        self.assertIn("Production", rendered)
        self.assertIn("complete day(s)", rendered)
        self.assertNotIn("Top API keys by usage", rendered)
        self.assertNotIn("Input tokens", rendered)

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
            "AI Usage Alert: alert · AWS Bedrock $10.00 · Anthropic Workspace Cost unavailable",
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
