from __future__ import annotations

import datetime as dt
from decimal import Decimal
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "bedrock-customer-usage" / "scripts" / "bedrock_spend_guard.py"
EXAMPLE_PATH = REPO_ROOT / "bedrock-customer-usage" / "spend-guard.example.toml"

ACCOUNT = "123456789012"
DENY_ARN = f"arn:aws:iam::{ACCOUNT}:policy/BedrockSpendGuardStop-acme"
PATH = "/bedrock-customers/acme/"
OPUS = f"arn:aws:bedrock:us-east-1:{ACCOUNT}:inference-profile/global.anthropic.claude-big"
START = int(dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc).timestamp())


def load_module():
    spec = importlib.util.spec_from_file_location("bedrock_spend_guard", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = load_module()


def config_text(state_path: str, **overrides) -> str:
    values = {
        "mode": "enforce",
        "cap_usd": 100,
        "stop_at_usd": 90,
        "customer_tag": None,
        "fail_closed_minutes": 15,
        "stop_policy_arn": DENY_ARN,
    }
    values.update(overrides)
    deny = f'stop_policy_arn = "{values["stop_policy_arn"]}"\n' if values["stop_policy_arn"] else ""
    tag = f'customer_tag = "{values["customer_tag"]}"\n' if values["customer_tag"] else ""
    return f"""
[guard]
name = "acme"
customer_path = "{PATH}"
{tag}{deny}window_start = "2026-01-01T00:00:00Z"
cap_usd = {values["cap_usd"]}
stop_at_usd = {values["stop_at_usd"]}
mode = "{values["mode"]}"
fail_closed_minutes = {values["fail_closed_minutes"]}
settle_lag_minutes = 10
bucket_minutes = 5

[[guard.log_groups]]
region = "us-east-1"
name = "/aws/bedrock/invocations"

[state]
backend = "file"
path = "{state_path}"

[heartbeat]
namespace = "BedrockSpendGuard"
region = "us-east-1"

[prices."anthropic.claude-big"]
input = 10
output = 50
cache_read = 1
cache_write = 12.5
"""


class FakeAws:
    """An in-memory AWS account: IAM users and credentials, and log records."""

    def __init__(self):
        self.users: dict[str, dict] = {}
        self.records: list[dict] = []  # {time, principal, model, tokens}
        self.calls: list[tuple[str, str]] = []
        self.writes: list[tuple[str, dict]] = []
        self.fail: set[str] = set()
        self.metrics: list[dict] = []
        self.queries: dict[str, dict] = {}
        self.page_size = 100
        self.now = None  # set by the test case before each run

    # -- test helpers --
    def add_user(self, name, path=PATH, customer="acme", keys=("Active",), bearer=()):
        self.users[name] = {
            "UserName": name,
            "Path": path,
            "Arn": f"arn:aws:iam::{ACCOUNT}:user{path}{name}",
            "Tags": [{"Key": "customer", "Value": customer}],
            "Keys": [
                {"AccessKeyId": f"AKIA{name.upper()}{i:04d}XXXX", "Status": s}
                for i, s in enumerate(keys)
            ],
            "Bearer": [
                {"ServiceSpecificCredentialId": f"ACCA{name.upper()}{i:04d}", "Status": s}
                for i, s in enumerate(bearer)
            ],
            "Attached": [],
        }
        return self.users[name]

    def spend(self, user, when, input=0, output=0, cache_read=0, cache_write=0,
              model=OPUS, delivered=None):
        """A call at `when`. Its log record can be read from `delivered` on."""
        arn = user if user.startswith("arn:") else self.users[user]["Arn"]
        self.records.append(
            {"time": when, "principal": arn, "model": model,
             "delivered": when if delivered is None else delivered,
             "tokens": [input, output, cache_read, cache_write]}
        )

    def active_credentials(self):
        return [
            (name, c.get("AccessKeyId") or c.get("ServiceSpecificCredentialId"))
            for name, user in self.users.items()
            for c in user["Keys"] + user["Bearer"]
            if c["Status"] == "Active"
        ]

    # -- the Aws callable --
    def __call__(self, service, operation, region, params):
        self.calls.append((service, operation))
        if operation in self.fail or service in self.fail:
            raise RuntimeError(f"{operation} failed (test)")
        return getattr(self, f"_{service}_{operation}")(region, params)

    def _iam_ListUsers(self, region, params):
        matching = [
            u for u in self.users.values() if u["Path"].startswith(params["PathPrefix"])
        ]
        start = int(params.get("Marker", 0))
        page = matching[start : start + self.page_size]
        response = {
            "Users": [{k: u[k] for k in ("UserName", "Path", "Arn")} for u in page],
            "IsTruncated": start + self.page_size < len(matching),
        }
        if response["IsTruncated"]:
            response["Marker"] = str(start + self.page_size)
        return response

    def _iam_ListUserTags(self, region, params):
        return {"Tags": self.users[params["UserName"]]["Tags"]}

    def _iam_ListAccessKeys(self, region, params):
        return {"AccessKeyMetadata": self.users[params["UserName"]]["Keys"]}

    def _iam_ListServiceSpecificCredentials(self, region, params):
        assert params["ServiceName"] == "bedrock.amazonaws.com"
        return {"ServiceSpecificCredentials": self.users[params["UserName"]]["Bearer"]}

    def _iam_AttachUserPolicy(self, region, params):
        self.writes.append(("AttachUserPolicy", params))
        attached = self.users[params["UserName"]]["Attached"]
        if params["PolicyArn"] not in attached:
            attached.append(params["PolicyArn"])
        return {}

    def _iam_UpdateAccessKey(self, region, params):
        self.writes.append(("UpdateAccessKey", params))
        for key in self.users[params["UserName"]]["Keys"]:
            if key["AccessKeyId"] == params["AccessKeyId"]:
                key["Status"] = params["Status"]
        return {}

    def _iam_UpdateServiceSpecificCredential(self, region, params):
        self.writes.append(("UpdateServiceSpecificCredential", params))
        for credential in self.users[params["UserName"]]["Bearer"]:
            if credential["ServiceSpecificCredentialId"] == params["ServiceSpecificCredentialId"]:
                credential["Status"] = params["Status"]
        return {}

    def _logs_StartQuery(self, region, params):
        query_id = f"q{len(self.queries)}"
        self.queries[query_id] = params
        return {"queryId": query_id}

    def _logs_GetQueryResults(self, region, params):
        query = self.queries[params["queryId"]]
        text = query["queryString"]
        # CloudWatch rejects these as column names (seen on the real service).
        assert " as output," not in text and " as input," not in text, text
        marker = text.split("like '", 1)[1].split("'", 1)[0]
        minutes = int(text.split("bin(", 1)[1].split("m)", 1)[0])
        groups: dict[tuple, list[int]] = {}
        for record in self.records:
            # Like CloudWatch, both ends of the time range are inclusive.
            if not query["startTime"] <= record["time"] <= query["endTime"]:
                continue
            if self.now is not None and record["delivered"] > self.now:
                continue
            if marker not in record["principal"]:
                continue
            bucket = record["time"] - record["time"] % (minutes * 60)
            key = (record["principal"], record["model"], bucket)
            totals = groups.setdefault(key, [0, 0, 0, 0, 0])
            totals[0] += 1
            for index, value in enumerate(record["tokens"]):
                totals[index + 1] += value
        results = []
        for (principal, model, bucket), totals in groups.items():
            stamp = dt.datetime.fromtimestamp(bucket, dt.timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S.000"
            )
            row = {"principal": principal, "modelId": model, "bucket": stamp,
                   "calls": totals[0], "inputTokens": totals[1],
                   "outputTokens": totals[2], "cacheReadTokens": totals[3],
                   "cacheWriteTokens": totals[4]}
            results.append([{"field": k, "value": str(v)} for k, v in row.items()])
        return {"status": "Complete", "results": results[: query["limit"]]}

    def _cloudwatch_PutMetricData(self, region, params):
        self.metrics.append(params)
        return {}


class GuardTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = str(Path(self.tmp.name) / "state.json")
        self.aws = FakeAws()

    def cfg(self, **overrides):
        return guard.parse_config(config_text(self.state_path, **overrides))

    def run_guard(self, now, **overrides):
        self.aws.now = now
        return guard.run_guard(self.cfg(**overrides), self.aws, now=now, sleep=lambda s: None)


class ConfigTests(unittest.TestCase):
    def good(self, **replace):
        text = config_text("/tmp/state.json")
        for old, new in replace.items():
            self.assertIn(old, text)
            text = text.replace(old, new)
        return text

    def test_path_must_be_one_customer_folder(self):
        for bad in ("/", "/bedrock-customers/", "/bedrock-customers/a/b/",
                    "/other/acme/", "/bedrock-customers/acme", "/bedrock-customers/*/"):
            with self.subTest(path=bad), self.assertRaises(guard.ConfigError):
                guard.parse_config(self.good(**{f'"{PATH}"': f'"{bad}"'}))

    def test_default_mode_is_dry_run(self):
        cfg = guard.parse_config(self.good(**{'mode = "enforce"\n': ""}))
        self.assertEqual(cfg["mode"], "dry-run")

    def test_stop_at_may_not_exceed_cap(self):
        with self.assertRaises(guard.ConfigError):
            guard.parse_config(self.good(**{"stop_at_usd = 90": "stop_at_usd = 101"}))

    def test_zero_price_is_refused(self):
        with self.assertRaises(guard.ConfigError):
            guard.parse_config(self.good(**{"output = 50": "output = 0"}))

    def test_example_file_is_refused_until_prices_are_filled_in(self):
        with self.assertRaisesRegex(guard.ConfigError, "above zero"):
            guard.parse_config(EXAMPLE_PATH.read_text(encoding="utf-8"))

    def test_window_start_needs_a_time_zone(self):
        with self.assertRaises(guard.ConfigError):
            guard.parse_config(self.good(**{"T00:00:00Z": "T00:00:00"}))


class ModelNameTests(unittest.TestCase):
    def test_every_way_of_addressing_a_model_gives_one_name(self):
        for model_id in (
            OPUS,
            "anthropic.claude-big",
            "us.anthropic.claude-big",
            "anthropic.claude-big-20260101-v1:0",
            "apac.anthropic.claude-big-20260101-v1:0",
            "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-big-v2:1",
        ):
            with self.subTest(model_id=model_id):
                self.assertEqual(guard.normalize_model(model_id), "anthropic.claude-big")

    def test_a_sibling_model_keeps_its_own_name(self):
        self.assertEqual(
            guard.normalize_model("global.anthropic.claude-big-5"), "anthropic.claude-big-5"
        )


class SpendTests(GuardTestCase):
    def test_under_the_cap_nothing_is_touched(self):
        self.aws.add_user("alice")
        # 1M input ($10) + 1M output ($50) + 2M cache read ($2) + 1M cache write ($12.5)
        self.aws.spend("alice", START + 60, 1_000_000, 1_000_000, 2_000_000, 1_000_000)
        report = self.run_guard(START + 3600)
        self.assertTrue(report["measured"])
        self.assertEqual(report["spend_usd"], "74.50")
        self.assertEqual(report["remaining_usd"], "25.50")
        self.assertIsNone(report["stop_reason"])
        self.assertEqual(self.aws.writes, [])
        self.assertEqual(len(self.aws.active_credentials()), 1)

    def test_at_the_stop_line_every_credential_is_stopped(self):
        self.aws.add_user("alice", keys=("Active", "Inactive"), bearer=("Active",))
        self.aws.add_user("bob", keys=("Active",))
        self.aws.spend("alice", START + 60, output=1_000_000)  # $50
        self.aws.spend("bob", START + 120, output=800_000)  # $40 -> exactly $90
        report = self.run_guard(START + 3600)
        self.assertEqual(report["spend_usd"], "90.00")
        self.assertEqual(report["stop_reason"], "cap")
        self.assertEqual(self.aws.active_credentials(), [])
        for user in self.aws.users.values():
            self.assertEqual(user["Attached"], [DENY_ARN])
        # The guard only ever names a policy; it never writes policy text.
        self.assertNotIn("PutUserPolicy", [name for name, _ in self.aws.writes])
        self.assertTrue(all(a["done"] for a in report["actions"]))
        self.assertNotIn("stop_failed", report)

    def test_without_a_deny_policy_the_credentials_are_still_switched_off(self):
        self.aws.add_user("alice", bearer=("Active",))
        self.aws.spend("alice", START + 60, output=2_000_000)
        report = self.run_guard(START + 3600, stop_policy_arn=None)
        self.assertEqual(report["stop_reason"], "cap")
        self.assertEqual(self.aws.active_credentials(), [])
        self.assertEqual(self.aws.users["alice"]["Attached"], [])

    def test_a_cent_below_the_stop_line_is_left_alone(self):
        self.aws.add_user("alice")
        self.aws.spend("alice", START + 60, output=1_799_999)  # $89.99995
        report = self.run_guard(START + 3600)
        self.assertIsNone(report["stop_reason"])
        self.assertEqual(len(self.aws.active_credentials()), 1)

    def test_dry_run_reports_the_stop_and_changes_nothing(self):
        self.aws.add_user("alice", bearer=("Active",))
        self.aws.spend("alice", START + 60, output=2_000_000)
        report = self.run_guard(START + 3600, mode="dry-run")
        self.assertEqual(report["stop_reason"], "cap")
        self.assertEqual(
            sorted(a["action"] for a in report["actions"]),
            ["attach-deny-policy", "deactivate-access-key", "deactivate-bearer-key"],
        )
        self.assertFalse(any(a["done"] for a in report["actions"]))
        self.assertEqual(self.aws.writes, [])
        self.assertEqual(len(self.aws.active_credentials()), 2)

    def test_users_outside_the_customer_path_are_never_counted_or_stopped(self):
        self.aws.add_user("alice")
        self.aws.add_user("prod", path="/", customer="acme")
        self.aws.add_user("other", path="/bedrock-customers/other/", customer="acme")
        self.aws.add_user("lookalike", path="/bedrock-customers/acme-2/", customer="acme")
        for name in ("prod", "other", "lookalike"):
            self.aws.spend(name, START + 60, output=10_000_000)
        self.aws.spend("alice", START + 60, output=2_000_000)  # $100, over the line
        report = self.run_guard(START + 3600)
        self.assertEqual(report["spend_usd"], "100.00")
        self.assertEqual(report["stop_reason"], "cap")
        touched = {params["UserName"] for _, params in self.aws.writes}
        self.assertEqual(touched, {"alice"})
        self.assertEqual(
            sorted(name for name, _ in self.aws.active_credentials()),
            ["lookalike", "other", "prod"],
        )

    def test_customer_tag_separates_two_customers_in_one_path(self):
        self.aws.add_user("alice", customer="acme")
        self.aws.add_user("zed", customer="zeta")
        self.aws.spend("alice", START + 60, output=1_000_000)  # $50
        self.aws.spend("zed", START + 60, output=5_000_000)  # not acme's
        report = self.run_guard(START + 3600, customer_tag="acme")
        self.assertEqual(report["spend_usd"], "50.00")
        self.assertIsNone(report["stop_reason"])
        self.aws.spend("alice", START + 4000, output=1_000_000)  # acme now at $100
        report = self.run_guard(START + 7200, customer_tag="acme")
        self.assertEqual(report["stop_reason"], "cap")
        self.assertEqual([name for name, _ in self.aws.active_credentials()], ["zed"])

    def test_spend_before_the_window_is_not_counted(self):
        self.aws.add_user("alice")
        self.aws.spend("alice", START - 1, output=5_000_000)
        self.aws.spend("alice", START, output=1_000_000)
        report = self.run_guard(START + 3600)
        self.assertEqual(report["spend_usd"], "50.00")

    def test_a_deleted_user_still_counts_when_the_path_is_one_customer(self):
        self.aws.add_user("alice")
        gone = f"arn:aws:iam::{ACCOUNT}:user{PATH}gone"
        self.aws.spend(gone, START + 60, output=2_000_000)
        report = self.run_guard(START + 3600)
        self.assertEqual(report["spend_usd"], "100.00")
        self.assertEqual(report["stop_reason"], "cap")

    def test_an_unpriced_model_is_charged_the_highest_rate(self):
        self.aws.add_user("alice")
        self.aws.spend("alice", START + 60, output=1_000_000, model="global.vendor.new-model")
        report = self.run_guard(START + 3600)
        self.assertEqual(report["spend_usd"], "50.00")
        self.assertTrue(any("vendor.new-model" in w for w in report["warnings"]))

    def test_users_are_read_across_pages(self):
        self.aws.page_size = 2
        for index in range(5):
            self.aws.add_user(f"u{index}")
            self.aws.spend(f"u{index}", START + 60, output=400_000)  # $20 each
        report = self.run_guard(START + 3600)
        self.assertEqual(report["users"], 5)
        self.assertEqual(report["spend_usd"], "100.00")
        self.assertEqual(self.aws.active_credentials(), [])


class RunToRunTests(GuardTestCase):
    def test_many_runs_count_every_record_exactly_once(self):
        self.aws.add_user("alice")
        # One record every 97 seconds for 30 hours, including bucket edges.
        end = START + 30 * 3600
        times = list(range(START, end, 97)) + [START + 300, START + 6 * 3600, START + 3600]
        for when in times:
            self.aws.spend("alice", when, input=1000)
        cfg_overrides = {"cap_usd": 10_000_000, "stop_at_usd": 10_000_000}

        # Runs at uneven gaps: a few minutes, then a long outage, then minutes.
        run_times = [START + 200, START + 500, START + 790, START + 1100]
        run_times += [START + 14 * 3600 + 13]  # after a 14 hour gap: chunked catch-up
        run_times += list(range(START + 14 * 3600 + 300, end + 1200, 287))
        report = None
        for now in run_times:
            report = self.run_guard(now, **cfg_overrides)
            expected = sum(1000 for when in times if when <= now)
            self.assertEqual(
                report["tokens_by_model"]["anthropic.claude-big"][0], expected, f"at {now}"
            )
        self.assertEqual(report["tokens_by_model"]["anthropic.claude-big"][0], 1000 * len(times))

    def test_a_first_run_long_after_the_window_start_reads_all_of_it(self):
        self.aws.add_user("alice")
        self.aws.spend("alice", START + 5, output=1_000_000)
        self.aws.spend("alice", START + 40 * 3600, output=500_000)
        report = self.run_guard(START + 3 * 86400)
        self.assertEqual(report["spend_usd"], "75.00")
        self.assertGreater(report["log_queries"], 10)

    def test_lost_state_gives_the_same_total(self):
        self.aws.add_user("alice")
        for hour in range(10):
            self.aws.spend("alice", START + hour * 3600 + 5, output=100_000)
        first = self.run_guard(START + 11 * 3600, cap_usd=1000, stop_at_usd=1000)
        Path(self.state_path).unlink()
        second = self.run_guard(START + 11 * 3600 + 300, cap_usd=1000, stop_at_usd=1000)
        self.assertEqual(first["spend_usd"], "50.00")
        self.assertEqual(second["spend_usd"], "50.00")

    def test_settled_spend_is_not_read_again(self):
        self.aws.add_user("alice")
        self.aws.spend("alice", START + 5, output=1_000_000)
        self.run_guard(START + 3600)
        self.aws.queries.clear()
        self.run_guard(START + 3900)
        starts = [q["startTime"] for q in self.aws.queries.values()]
        self.assertTrue(all(s >= START + 3000 for s in starts), starts)

    def test_a_log_record_delivered_late_is_still_counted(self):
        self.aws.add_user("alice")
        call = START + 3600 + 30
        # The record reaches the log group 7 minutes after the call.
        self.aws.spend("alice", call, output=1_000_000, delivered=call + 7 * 60)
        before = self.run_guard(call + 6 * 60)
        after = self.run_guard(call + 9 * 60)
        later = self.run_guard(call + 3600)
        self.assertEqual(before["spend_usd"], "0.00")
        self.assertEqual(after["spend_usd"], "50.00")
        self.assertEqual(later["spend_usd"], "50.00")

    def test_once_stopped_a_reactivated_key_is_stopped_again(self):
        user = self.aws.add_user("alice")
        self.aws.spend("alice", START + 60, output=2_000_000)
        self.run_guard(START + 3600)
        user["Keys"][0]["Status"] = "Active"
        user["Attached"].clear()
        report = self.run_guard(START + 3900)
        self.assertEqual(report["stop_reason"], "cap")
        self.assertEqual(self.aws.active_credentials(), [])
        self.assertEqual(user["Attached"], [DENY_ARN])
        self.assertEqual(report["stopped_since"]["at"], START + 3600)


class BlindTests(GuardTestCase):
    def test_a_short_outage_does_not_stop_the_customer(self):
        self.aws.add_user("alice")
        self.aws.fail.add("StartQuery")
        first = self.run_guard(START + 3600)
        second = self.run_guard(START + 3600 + 14 * 60)
        for report in (first, second):
            self.assertFalse(report["measured"])
            self.assertIsNone(report["stop_reason"])
        self.assertEqual(second["blind_seconds"], 14 * 60)
        self.assertEqual(self.aws.writes, [])

    def test_blind_for_the_limit_stops_the_customer(self):
        self.aws.add_user("alice", bearer=("Active",))
        self.aws.fail.add("StartQuery")
        self.run_guard(START + 3600)
        report = self.run_guard(START + 3600 + 15 * 60)
        self.assertEqual(report["stop_reason"], "blind")
        self.assertEqual(self.aws.active_credentials(), [])

    def test_recovery_resets_the_blind_clock(self):
        self.aws.add_user("alice")
        self.aws.fail.add("StartQuery")
        self.run_guard(START + 3600)
        self.aws.fail.clear()
        self.assertTrue(self.run_guard(START + 3600 + 600)["measured"])
        self.aws.fail.add("StartQuery")
        report = self.run_guard(START + 3600 + 1200)
        self.assertEqual(report["blind_seconds"], 0)
        self.assertIsNone(report["stop_reason"])

    def test_a_query_that_fills_the_row_limit_counts_as_blind(self):
        self.aws.add_user("alice")
        original = guard.QUERY_ROW_LIMIT
        guard.QUERY_ROW_LIMIT = 3
        self.addCleanup(setattr, guard, "QUERY_ROW_LIMIT", original)
        for index in range(5):
            self.aws.spend("alice", START + 60 + index * 300, output=1)
        report = self.run_guard(START + 3600)
        self.assertFalse(report["measured"])
        self.assertIn("the limit", report["measurement_error"])

    def test_blind_and_unable_to_save_state_stops_at_once(self):
        self.aws.add_user("alice")
        self.aws.fail.add("StartQuery")
        blocked = Path(self.tmp.name) / "blocked"
        blocked.write_text("a file where the state folder should be")
        self.state_path = str(blocked / "state.json")
        report = self.run_guard(START + 3600)
        self.assertEqual(report["stop_reason"], "blind")
        self.assertEqual(self.aws.active_credentials(), [])

    def test_iam_listing_failure_is_blind_and_reported_when_it_cannot_stop(self):
        self.aws.add_user("alice")
        self.aws.fail.add("ListUsers")
        self.run_guard(START + 3600)
        report = self.run_guard(START + 3600 + 16 * 60)
        self.assertEqual(report["stop_reason"], "blind")
        self.assertIn("could not list", report["stop_failed"])

    def test_a_failed_stop_action_is_reported_and_the_rest_still_run(self):
        self.aws.add_user("alice", bearer=("Active",))
        self.aws.spend("alice", START + 60, output=2_000_000)
        self.aws.fail.add("UpdateAccessKey")
        report = self.run_guard(START + 3600)
        self.assertIn("stop_failed", report)
        self.assertEqual(self.aws.users["alice"]["Attached"], [DENY_ARN])
        self.assertEqual(self.aws.users["alice"]["Bearer"][0]["Status"], "Inactive")


class HeartbeatTests(GuardTestCase):
    def names(self):
        return {m["MetricName"]: m["Value"] for m in self.aws.metrics[-1]["MetricData"]}

    def test_every_run_sends_a_heartbeat_with_the_spend(self):
        self.aws.add_user("alice")
        self.aws.spend("alice", START + 60, output=1_000_000)
        self.run_guard(START + 3600)
        values = self.names()
        self.assertEqual(values["Heartbeat"], 1.0)
        self.assertEqual(values["MeasurementOk"], 1.0)
        self.assertEqual(values["SpendUsd"], 50.0)
        self.assertEqual(values["RemainingUsd"], 50.0)

    def test_a_blind_run_still_sends_a_heartbeat(self):
        self.aws.add_user("alice")
        self.aws.fail.add("StartQuery")
        self.run_guard(START + 3600)
        values = self.names()
        self.assertEqual(values["MeasurementOk"], 0.0)
        self.assertNotIn("SpendUsd", values)

    def test_a_heartbeat_failure_does_not_block_the_stop(self):
        self.aws.add_user("alice")
        self.aws.spend("alice", START + 60, output=2_000_000)
        self.aws.fail.add("cloudwatch")
        report = self.run_guard(START + 3600)
        self.assertEqual(self.aws.active_credentials(), [])
        self.assertTrue(any("heartbeat" in w for w in report["warnings"]))


class PricingTests(unittest.TestCase):
    def test_prices_are_exact_decimals(self):
        cfg = guard.parse_config(config_text("/tmp/x"))
        total, by_model, unpriced = guard.price_tokens(
            cfg, {"anthropic.claude-big": [1, 1, 1, 1]}
        )
        self.assertEqual(total, Decimal("0.0000735"))
        self.assertEqual(unpriced, [])


if __name__ == "__main__":
    unittest.main()
