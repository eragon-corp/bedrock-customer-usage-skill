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
        self.price_list: dict[tuple[str, str], list[tuple[str, float]]] = {}
        self.ssm: dict[str, str] = {}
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
              model=OPUS, delivered=None, write_5m=0, write_1h=0):
        """A call at `when`. Its log record can be read from `delivered` on."""
        arn = user if user.startswith("arn:") else self.users[user]["Arn"]
        self.records.append(
            {"time": when, "principal": arn, "model": model,
             "delivered": when if delivered is None else delivered,
             "tokens": [input, output, cache_read, cache_write, write_5m, write_1h]}
        )

    def list_price(self, name, region, rows):
        """Price List entries: rows of (usagetype, USD per 1M tokens)."""
        self.price_list.setdefault((name, region), []).extend(rows)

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
        long_from = int(text.split("cwTok) / ", 1)[1].split(")", 1)[0])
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
            tokens = record["tokens"]
            long = min((tokens[0] + tokens[2] + tokens[3]) // long_from, 1)
            key = (record["principal"], record["model"], long, bucket)
            totals = groups.setdefault(key, [0] * 7)
            totals[0] += 1
            for index, value in enumerate(record["tokens"]):
                totals[index + 1] += value
        results = []
        for (principal, model, long, bucket), totals in groups.items():
            stamp = dt.datetime.fromtimestamp(bucket, dt.timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S.000"
            )
            row = {"principal": principal, "modelId": model, "longCtx": long,
                   "bucket": stamp, "calls": totals[0]}
            row.update(zip(guard.QUERY_COLUMNS, totals[1:]))
            results.append([{"field": k, "value": str(v)} for k, v in row.items()])
        return {"status": "Complete", "results": results[: query["limit"]]}

    def _pricing_GetProducts(self, region, params):
        assert region == "us-east-1"
        filters = {f["Field"]: f["Value"] for f in params["Filters"]}
        rows = self.price_list.get((filters["model"], filters["regionCode"]), [])
        items = [
            json.dumps({
                "product": {"attributes": {"usagetype": usagetype}},
                "terms": {"OnDemand": {"t": {"priceDimensions": {"d": {
                    "unit": "1M tokens", "pricePerUnit": {"USD": str(rate)}}}}}},
            })
            for usagetype, rate in rows
        ]
        return {"PriceList": items}

    def _ssm_GetParameter(self, region, params):
        if params["Name"] not in self.ssm:
            raise RuntimeError("ParameterNotFound (test)")
        return {"Parameter": {"Value": self.ssm[params["Name"]]}}

    def _iam_DetachUserPolicy(self, region, params):
        self.writes.append(("DetachUserPolicy", params))
        attached = self.users[params["UserName"]]["Attached"]
        if params["PolicyArn"] not in attached:
            raise RuntimeError("NoSuchEntity (test)")
        attached.remove(params["PolicyArn"])
        return {}

    def _cloudwatch_PutMetricData(self, region, params):
        self.metrics.append(params)
        return {}


class GuardTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = str(Path(self.tmp.name) / "state.json")
        self.limits_path = str(Path(self.tmp.name) / "limits.json")
        self.aws = FakeAws()
        guard._PRICE_CACHE.clear()
        self.extra = ""

    def set_limits(self, limits):
        Path(self.limits_path).write_text(
            limits if isinstance(limits, str) else json.dumps(limits)
        )

    def cfg(self, **overrides):
        text = config_text(self.state_path, **overrides)
        extra = self.extra + f'\n[limits]\nbackend = "file"\npath = "{self.limits_path}"\n'
        # Extra [guard] keys go right after the [guard] header.
        guard_keys, _, tables = extra.partition("\n[")
        text = text.replace("[guard]\n", "[guard]\n" + guard_keys + "\n", 1)
        return guard.parse_config(text + "\n[" + tables)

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
        total, by_model, unpriced, _ = guard.price_tokens(
            cfg, FakeAws(), {"us-east-1|global|anthropic.claude-big|0": [1, 1, 1, 1, 0, 0]}, 0
        )
        self.assertEqual(total, Decimal("0.0000735"))
        self.assertEqual(unpriced, [])

    def test_price_list_names(self):
        for model, name in (
            ("anthropic.claude-opus-4-8", "Claude Opus 4.8"),
            ("anthropic.claude-opus-5", "Claude Opus 5"),
            ("anthropic.claude-haiku-5-5", "Claude Haiku 5.5"),
            ("anthropic.claude-3-5-sonnet", "Claude 3.5 Sonnet"),
            ("anthropic.claude-mythos-preview", "Claude Mythos Preview"),
            ("vendor.other", None),
        ):
            with self.subTest(model=model):
                self.assertEqual(guard.price_list_name(model), name)

    def test_both_usage_type_spellings_are_read(self):
        for usagetype, slot in (
            ("USE1-MP:USE1_input_tokens_global_standard-Units", ("global", "0", "input")),
            ("USE1-MP:USE1_output_tokens_standard-Units", ("regional", "0", "output")),
            ("USE1-MP:USE1_cache_write_tokens_1h_global_standard-Units",
             ("global", "0", "cache_write_1h")),
            ("USE1-MP:USE1_cache_write_tokens_long_ctx_global_standard-Units",
             ("global", "1", "cache_write_5m")),
            ("USE1-MP:USE1_cache_read_tokens_standard-Units", ("regional", "0", "cache_read")),
            ("USE1-MP:USE1_input_tokens_global_batch-Units", None),
            ("APS1-CacheWrite1hInputTokenCount_Global-Units",
             ("global", "0", "cache_write_1h")),
            ("APS1-CacheReadInputTokenCount-Units", ("regional", "0", "cache_read")),
            ("APS1-InputTokenCount_Global-Units", ("global", "0", "input")),
            ("APS1-Reserved_1Month_InputTPM_Global-Units", None),
        ):
            with self.subTest(usagetype=usagetype):
                self.assertEqual(guard._rate_slot(usagetype), slot)


NEW = f"arn:aws:bedrock:ap-southeast-1:{ACCOUNT}:inference-profile/global.anthropic.claude-new-9"
NEW_US = f"arn:aws:bedrock:us-east-1:{ACCOUNT}:inference-profile/us.anthropic.claude-new-9"


class PriceListTests(GuardTestCase):
    """Each call is priced by its real model, region and routing."""

    def setUp(self):
        super().setUp()
        self.aws.add_user("alice")
        self.aws.list_price("Claude New 9", "ap-southeast-1", [
            ("APS1_input_tokens_global_standard-Units", 2),
            ("APS1_output_tokens_global_standard-Units", 10),
            ("APS1_cache_read_tokens_global_standard-Units", 0.2),
            ("APS1_cache_write_tokens_global_standard-Units", 2.5),
            ("APS1_cache_write_tokens_1h_global_standard-Units", 4),
            ("APS1_input_tokens_long_ctx_global_standard-Units", 4),
            ("APS1_output_tokens_long_ctx_global_standard-Units", 15),
            ("APS1_input_tokens_global_batch-Units", 1),
        ])

    def test_a_new_model_is_priced_from_the_price_list(self):
        for minute in range(10):  # ten calls, each well under long context
            self.aws.spend("alice", START + 60 * minute, 100_000, 100_000, 100_000, model=NEW)
        report = self.run_guard(START + 3600)
        # 1M each: $2 input + $10 output + $0.2 cache read
        self.assertEqual(report["spend_usd"], "12.20")
        self.assertEqual(report["unpriced_models"], [])
        self.assertEqual(
            report["price_sources"]["ap-southeast-1|global|anthropic.claude-new-9|0"],
            "price-list",
        )

    def test_cache_writes_use_the_split_when_the_log_has_it(self):
        # 3M written: 1M said 5-minute, 1M said 1-hour, 1M not said (1-hour rate).
        for minute in range(20):
            self.aws.spend("alice", START + 60 * minute, cache_write=150_000,
                           write_5m=50_000, write_1h=50_000, model=NEW)
        report = self.run_guard(START + 3600)
        self.assertEqual(report["spend_usd"], "10.50")  # 2.5 + 4 + 4

    def test_a_long_prompt_is_priced_at_the_long_context_rate(self):
        self.aws.spend("alice", START + 60, input=150_000, cache_read=60_000,
                       output=1_000_000, model=NEW)  # 210k prompt
        self.aws.spend("alice", START + 90, input=100_000, output=0, model=NEW)
        report = self.run_guard(START + 3600)
        # long: 0.15M*$4 + 0.06M*$0.4 (no long cache-read price: normal 0.2
        # times the 2x long input markup) + 1M*$15; short: 0.1M*$2
        self.assertEqual(report["spend_usd"], "15.82")

    def test_regional_routing_without_a_regional_price_is_global_plus_ten_percent(self):
        self.aws.list_price("Claude New 9", "us-east-1", [
            ("USE1_input_tokens_global_standard-Units", 2),
            ("USE1_output_tokens_global_standard-Units", 10),
        ])
        self.aws.spend("alice", START + 60, output=1_000_000, model=NEW_US)
        report = self.run_guard(START + 3600)
        self.assertEqual(report["spend_usd"], "11.00")

    def test_a_config_price_replaces_the_price_list(self):
        self.aws.spend("alice", START + 60, output=1_000_000, model=NEW)
        self.extra = ""
        text_extra = (
            '\n[prices."anthropic.claude-new-9"]\ninput = 1\noutput = 8.8\n'
            "cache_read = 0.1\ncache_write = 1.25\n"
        )
        self.aws.now = START + 3600
        cfg = guard.parse_config(config_text(self.state_path) + text_extra)
        report = guard.run_guard(cfg, self.aws, now=START + 3600, sleep=lambda s: None)
        self.assertEqual(report["spend_usd"], "8.80")

    def test_the_price_list_is_read_once_and_kept(self):
        self.aws.spend("alice", START + 60, output=1_000_000, model=NEW)
        self.run_guard(START + 3600)
        self.run_guard(START + 3900)
        self.assertEqual(self.aws.calls.count(("pricing", "GetProducts")), 1)

    def test_a_price_list_outage_uses_the_kept_prices(self):
        self.aws.spend("alice", START + 60, output=1_000_000, model=NEW)
        self.run_guard(START + 3600)
        self.aws.fail.add("GetProducts")
        report = self.run_guard(START + 3600 + guard.PRICE_CACHE_SECONDS + 60)
        self.assertEqual(report["spend_usd"], "10.00")

    def test_a_price_list_outage_with_nothing_kept_is_blind(self):
        self.aws.spend("alice", START + 60, output=1_000_000, model=NEW)
        self.aws.fail.add("GetProducts")
        report = self.run_guard(START + 3600)
        self.assertFalse(report["measured"])


class PeriodTests(unittest.TestCase):
    def at(self, text):
        return int(dt.datetime.fromisoformat(text).timestamp())

    def test_monthly_periods_keep_the_day_and_time(self):
        start = self.at("2026-12-06T23:34:25+00:00")
        for now, expected in (
            ("2026-12-06T23:34:25+00:00", ("2026-12-06T23:34:25+00:00", "2027-01-06T23:34:25+00:00")),
            ("2027-01-06T23:34:24+00:00", ("2026-12-06T23:34:25+00:00", "2027-01-06T23:34:25+00:00")),
            ("2027-01-06T23:34:25+00:00", ("2027-01-06T23:34:25+00:00", "2027-02-06T23:34:25+00:00")),
            ("2027-03-01T00:00:00+00:00", ("2027-02-06T23:34:25+00:00", "2027-03-06T23:34:25+00:00")),
        ):
            with self.subTest(now=now):
                got = guard.current_period(start, "monthly", self.at(now))
                self.assertEqual(got, tuple(self.at(t) for t in expected))

    def test_a_month_end_start_uses_the_last_day_of_short_months(self):
        start = self.at("2027-01-31T00:00:00+00:00")
        got = guard.current_period(start, "monthly", self.at("2027-03-01T00:00:00+00:00"))
        self.assertEqual(got, (self.at("2027-02-28T00:00:00+00:00"),
                               self.at("2027-03-31T00:00:00+00:00")))


class AlertTests(GuardTestCase):
    def values(self):
        return {m["MetricName"]: m["Value"] for m in self.aws.metrics[-1]["MetricData"]}

    def test_quota_alert_at_the_threshold(self):
        self.aws.add_user("alice")
        self.aws.spend("alice", START + 60, output=1_500_000)  # $75 of $100
        self.assertEqual(self.values_after(START + 3600)["QuotaAlert"], 0.0)
        self.aws.spend("alice", START + 3700, output=100_000)  # $80
        values = self.values_after(START + 4500)
        self.assertEqual(values["QuotaAlert"], 1.0)
        self.assertEqual(values["UsedFraction"], 0.8)

    def values_after(self, now, **limits):
        if limits:
            self.set_limits(limits)
        self.run_guard(now)
        return self.values()

    def test_spend_per_hour_alert_is_hot_fixable(self):
        self.aws.add_user("alice")
        self.set_limits({"cap_usd": 10_000, "alert_usd_per_hour": 100})
        for minute in range(0, 135, 5):
            self.aws.spend("alice", START + minute * 60, output=60_000)  # $3 per 5 minutes
        report = None
        for minute in range(5, 125, 5):
            report = self.run_guard(START + minute * 60)
        self.assertEqual(report["usd_per_hour"], "36.00")
        self.assertEqual(self.values()["BurnAlert"], 0.0)
        self.set_limits({"cap_usd": 10_000, "alert_usd_per_hour": 30})
        self.run_guard(START + 130 * 60)
        self.assertEqual(self.values()["BurnAlert"], 1.0)


class LimitsTests(GuardTestCase):
    """Cap, stop line and window can be changed at run time, and the quota
    can refresh. The guard re-opens what it closed itself."""

    def setUp(self):
        super().setUp()
        self.aws.add_user("alice", keys=("Active", "Inactive"), bearer=("Active",))
        self.extra = "auto_resume = true"

    def test_raising_the_cap_at_run_time_reopens_the_customer(self):
        self.aws.spend("alice", START + 60, output=2_000_000)  # $100
        self.assertEqual(self.run_guard(START + 3600)["stop_reason"], "cap")
        self.assertEqual(self.aws.active_credentials(), [])
        self.set_limits({"cap_usd": 300})
        report = self.run_guard(START + 3660)
        self.assertEqual(report["limits_source"], "override")
        self.assertEqual(report["stop_at_usd"], "290")  # keeps the $10 margin
        self.assertTrue(report["resumed"])
        self.assertEqual(self.aws.users["alice"]["Attached"], [])
        # Only what the guard switched off comes back on.
        self.assertEqual(
            [k["Status"] for k in self.aws.users["alice"]["Keys"]], ["Active", "Inactive"]
        )
        self.assertEqual(self.aws.users["alice"]["Bearer"][0]["Status"], "Active")

    def test_without_auto_resume_nothing_is_reopened(self):
        self.extra = ""
        self.aws.spend("alice", START + 60, output=2_000_000)
        self.run_guard(START + 3600)
        self.set_limits({"cap_usd": 300})
        report = self.run_guard(START + 3660)
        self.assertNotIn("resumed", report)
        self.assertEqual(self.aws.active_credentials(), [])

    def test_the_quota_refreshes_every_period(self):
        self.set_limits({"refresh": 1})
        self.aws.spend("alice", START + 60, output=2_000_000)  # $100 on day 1
        self.assertEqual(self.run_guard(START + 3600)["stop_reason"], "cap")
        report = self.run_guard(START + 86400 + 600)  # day 2: a fresh quota
        self.assertEqual(report["spend_usd"], "0.00")
        self.assertTrue(report["resumed"])
        self.assertEqual(len(self.aws.active_credentials()), 2)
        self.assertEqual(report["period_start"], "2026-01-02T00:00:00+00:00")
        self.aws.spend("alice", START + 86400 + 700, output=2_000_000)
        self.assertEqual(self.run_guard(START + 86400 + 4000)["stop_reason"], "cap")

    def test_the_window_end_stops_and_moving_it_reopens(self):
        self.set_limits({"window_end": "2026-01-01T02:00:00Z"})
        self.assertIsNone(self.run_guard(START + 3600)["stop_reason"])
        report = self.run_guard(START + 7200)
        self.assertEqual(report["stop_reason"], "outside-window")
        self.assertEqual(self.aws.active_credentials(), [])
        self.set_limits({"window_end": "2026-02-01T00:00:00Z"})
        self.assertTrue(self.run_guard(START + 7300)["resumed"])

    def test_a_bad_override_keeps_the_last_good_one_and_says_so(self):
        self.aws.spend("alice", START + 60, output=2_000_000)  # $100
        self.set_limits({"cap_usd": 300})
        self.assertIsNone(self.run_guard(START + 3600)["stop_reason"])
        for bad in ('{"cap_usd": 5, "stop_at_usd": 50}', "{not json", '{"cap": 1}'):
            with self.subTest(bad=bad):
                self.set_limits(bad)
                report = self.run_guard(START + 3700)
                self.assertEqual(report["cap_usd"], "300")
                self.assertEqual(report["limits_source"], "last accepted override")
                self.assertTrue(any("not applied" in w for w in report["warnings"]))
                values = {m["MetricName"]: m["Value"] for m in self.aws.metrics[-1]["MetricData"]}
                self.assertEqual(values["LimitsOk"], 0.0)
                self.assertEqual(len(self.aws.active_credentials()), 2)

    def test_a_key_a_person_switched_off_stays_off(self):
        self.aws.spend("alice", START + 60, output=2_000_000)
        self.run_guard(START + 3600)
        # Switched off by the guard; then a person deletes the bearer key.
        self.aws.users["alice"]["Bearer"].clear()
        self.set_limits({"cap_usd": 300})
        report = self.run_guard(START + 3660)
        self.assertTrue(report["resumed"])
        self.assertEqual([k["Status"] for k in self.aws.users["alice"]["Keys"]],
                         ["Active", "Inactive"])

    def test_set_limits_changes_one_number_and_refuses_a_bad_one(self):
        cfg = self.cfg()
        out = guard.change_limits(cfg, self.aws, '{"cap_usd": 500, "refresh": "monthly"}')
        self.assertEqual(out["stop_at_usd"], "490")
        guard.change_limits(cfg, self.aws, '{"alert_usd_per_hour": 50}')
        self.assertEqual(
            json.loads(Path(self.limits_path).read_text()),
            {"cap_usd": 500, "refresh": "monthly", "alert_usd_per_hour": 50},
        )
        before = Path(self.limits_path).read_text()
        for bad in ('{"stop_at_usd": 900}', '{"refresh": "weekly"}', '{"cap": 1}', "[]"):
            with self.subTest(bad=bad), self.assertRaises((guard.ConfigError, ValueError)):
                guard.change_limits(cfg, self.aws, bad)
        self.assertEqual(Path(self.limits_path).read_text(), before)
        guard.change_limits(cfg, self.aws, '{"cap_usd": null}')
        self.assertNotIn("cap_usd", json.loads(Path(self.limits_path).read_text()))

    def test_check_limits_command_validates_without_writing(self):
        cfg = self.cfg()
        merged = guard.merge_limits(cfg, {"cap_usd": 500, "window_end": "2027-01-01T00:00:00Z"})
        self.assertEqual(merged["stop_at_usd"], Decimal(490))
        with self.assertRaises(guard.ConfigError):
            guard.merge_limits(cfg, {"window_end": "2025-01-01T00:00:00Z"})


if __name__ == "__main__":
    unittest.main()
