#!/usr/bin/env python3
"""Stop a customer's direct Bedrock credentials when their spend reaches a cap.

One run measures what the customer's IAM users have spent since the window
start (token counts from Bedrock model invocation logs, priced per call by
the model, region and routing actually used, at the AWS Price List rate or a
configured override), then stops their credentials if either

  * the spend has reached ``stop_at_usd`` (reason ``cap``), or
  * the spend could not be measured for ``fail_closed_minutes`` (reason
    ``blind``).

It also stops them outside the window (before ``window_start``, at or after
``window_end``; reason ``outside-window``).

The quota can refresh: with ``refresh = "monthly"`` (or a number of days) the
count starts again every period, measured from ``window_start``. The limits
(cap, stop line, window, refresh, alert thresholds) can be changed without a
deploy through the ``[limits]`` store, read on every run. The guard raises
alarms (via CloudWatch metrics) when a share of the quota is used or spend
per hour is high. With
``auto_resume`` the guard switches back on what it switched off itself, once
the customer is under the stop line and inside the window again.

It only ever acts on IAM users under one customer path below
``/bedrock-customers/``. The default mode is ``dry-run``, which reports what
it would do and changes nothing.

A scheduler runs it every few minutes (see SPEND_GUARD.md). It is not on the
request path: a call already in flight finishes, and spend during the few
minutes between runs is not prevented.
"""

from __future__ import annotations

import argparse
import datetime as dt
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import tomllib
from typing import Any, Callable

# An AWS call: (service, operation, region, params) -> response.
# ``operation`` is the API name, for example ("iam", "ListUsers").
Aws = Callable[[str, str, str | None, dict[str, Any]], dict[str, Any]]

# The only place this tool may act. A customer path is exactly one folder below.
CUSTOMER_ROOT = "/bedrock-customers/"
CUSTOMER_PATH_RE = re.compile(r"^/bedrock-customers/[A-Za-z0-9._-]+/$")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
LOG_GROUP_RE = re.compile(r"^[A-Za-z0-9._/#-]{1,512}$")

POLICY_ARN_RE = re.compile(r"^arn:aws[a-z-]*:iam::\d{12}:policy/[A-Za-z0-9+=,.@_/-]+$")
BEDROCK_SERVICE_NAME = "bedrock.amazonaws.com"

# Price kinds. A cache write costs more when it is kept for an hour.
RATE_KINDS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
# Token counts per usage key: input, output, cache read, all cache writes,
# and the cache writes the response body says were 5-minute or 1-hour ones
# (only some records say; the rest is charged at the 1-hour rate).
TOKEN_COUNTS = 6
# Column names in the log query. "output" alone is a reserved word there.
QUERY_COLUMNS = (
    "inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens",
    "cacheWrite5mTokens", "cacheWrite1hTokens",
)
MILLION = Decimal(1_000_000)
QUERY_ROW_LIMIT = 10_000
CATCH_UP_CHUNK_SECONDS = 6 * 3600
STATE_VERSION = 2
PRICE_SERVICE = "AmazonBedrockFoundationModels"
PRICE_API_REGION = "us-east-1"
PRICE_CACHE_SECONDS = 6 * 3600
# Seen on every model in the price list on 2026-12-06: in-region and
# geographic (us., eu., apac.) routing cost 10% more than global routing.
REGIONAL_MARKUP = Decimal("1.1")
# SSM standard parameters hold 4096 characters.
SSM_STATE_LIMIT = 4000


class ConfigError(ValueError):
    """The configuration is unsafe or incomplete. Nothing was touched."""


# The limits a person may change at run time, without a deploy.
LIMIT_KEYS = (
    "cap_usd", "stop_at_usd", "window_start", "window_end", "refresh",
    "alert_at_fraction", "alert_usd_per_hour",
)
LIMIT_FIELDS = LIMIT_KEYS
# Spend samples kept in the state to work out spend per hour.
BURN_WINDOW_SECONDS = 3600


class MeasurementError(RuntimeError):
    """Spend could not be measured this run."""


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


def _require(table: dict[str, Any], key: str, where: str) -> Any:
    if key not in table or table[key] in ("", None):
        raise ConfigError(f"missing {where}.{key}")
    return table[key]


def _parse_time(value: Any, where: str) -> int:
    if isinstance(value, dt.datetime):
        parsed = value
    else:
        try:
            parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError as exc:
            raise ConfigError(f"{where} is not an ISO time: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ConfigError(f"{where} needs a time zone, for example ...T00:00:00Z")
    return int(parsed.timestamp())


def _usd(value: Any, where: str) -> Decimal:
    try:
        amount = Decimal(str(value))
    except Exception as exc:  # noqa: BLE001 - any bad number is a config error
        raise ConfigError(f"{where} is not a number: {value!r}") from exc
    if not amount.is_finite() or amount < 0:
        raise ConfigError(f"{where} must be zero or more: {value!r}")
    return amount


def _refresh(value: Any, where: str) -> str | int | None:
    """None (no refresh), "monthly", or a whole number of days."""
    if value is None or value == "monthly":
        return value
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(f'{where} must be "monthly" or a whole number of days')
    return value


def _fraction(value: Any, where: str) -> Decimal:
    amount = _usd(value, where)
    if not 0 < amount <= 1:
        raise ConfigError(f"{where} must be above 0 and at most 1")
    return amount


def _add_months(epoch: int, months: int) -> int:
    """The same day and time ``months`` later (UTC), on the month's last day
    when it is shorter."""
    start = dt.datetime.fromtimestamp(epoch, dt.timezone.utc)
    index = start.month - 1 + months
    year, month = start.year + index // 12, index % 12 + 1
    next_first = dt.date(year + month // 12, month % 12 + 1, 1)
    day = min(start.day, (next_first - dt.timedelta(days=1)).day)
    return int(start.replace(year=year, month=month, day=day).timestamp())


def current_period(start: int, refresh: str | int | None, now: int) -> tuple[int, int | None]:
    """(start, end) of the quota period that holds ``now``."""
    if refresh is None or now < start:
        return start, (None if refresh is None else _period_step(start, refresh, 1))
    if refresh == "monthly":
        then = dt.datetime.fromtimestamp(start, dt.timezone.utc)
        current = dt.datetime.fromtimestamp(now, dt.timezone.utc)
        months = (current.year - then.year) * 12 + current.month - then.month
        while months > 0 and _add_months(start, months) > now:
            months -= 1
        return _add_months(start, months), _add_months(start, months + 1)
    step = refresh * 86400
    period_start = start + ((now - start) // step) * step
    return period_start, period_start + step


def _period_step(start: int, refresh: str | int, count: int) -> int:
    return _add_months(start, count) if refresh == "monthly" else start + refresh * 86400 * count


def _check_limits(limits: dict[str, Any], where: str) -> dict[str, Any]:
    if limits["cap_usd"] <= 0 or limits["stop_at_usd"] <= 0:
        raise ConfigError(f"{where}: cap_usd and stop_at_usd must be above zero")
    if limits["stop_at_usd"] > limits["cap_usd"]:
        raise ConfigError(f"{where}: stop_at_usd must not be above cap_usd")
    if limits["window_end"] is not None and limits["window_end"] <= limits["window_start"]:
        raise ConfigError(f"{where}: window_end must be after window_start")
    return limits


def merge_limits(base: dict[str, Any], override: Any) -> dict[str, Any]:
    """The deployed limits with a run-time override laid over them.

    ``override`` uses the names in LIMIT_KEYS. A null ``window_end``,
    ``refresh`` or ``alert_usd_per_hour`` removes that limit. A new cap without a new stop line
    keeps the deployed distance between the two. Raises ConfigError.
    """
    limits = {field: base[field] for field in LIMIT_FIELDS}
    if not override:
        return limits
    if not isinstance(override, dict):
        raise ConfigError("limits must be a JSON object")
    unknown = sorted(set(override) - set(LIMIT_KEYS))
    if unknown:
        raise ConfigError("limits has unknown keys: " + ", ".join(unknown))
    if "cap_usd" in override:
        limits["cap_usd"] = _usd(override["cap_usd"], "limits.cap_usd")
        limits["stop_at_usd"] = limits["cap_usd"] - (base["cap_usd"] - base["stop_at_usd"])
    if "stop_at_usd" in override:
        limits["stop_at_usd"] = _usd(override["stop_at_usd"], "limits.stop_at_usd")
    if "window_start" in override:
        limits["window_start"] = _parse_time(override["window_start"], "limits.window_start")
    if "window_end" in override:
        end = override["window_end"]
        limits["window_end"] = None if end is None else _parse_time(end, "limits.window_end")
    if "refresh" in override:
        limits["refresh"] = _refresh(override["refresh"], "limits.refresh")
    if "alert_at_fraction" in override:
        limits["alert_at_fraction"] = _fraction(
            override["alert_at_fraction"], "limits.alert_at_fraction"
        )
    if "alert_usd_per_hour" in override:
        rate = override["alert_usd_per_hour"]
        limits["alert_usd_per_hour"] = (
            None if rate is None else _usd(rate, "limits.alert_usd_per_hour")
        )
    return _check_limits(limits, "limits")


def _store(table: dict[str, Any], where: str) -> dict[str, str]:
    backend = str(table.get("backend", "file"))
    if backend == "file":
        return {"backend": "file", "path": str(_require(table, "path", where))}
    if backend == "ssm":
        return {
            "backend": "ssm",
            "parameter": str(_require(table, "parameter", where)),
            "region": str(_require(table, "region", where)),
        }
    raise ConfigError(f"{where}.backend must be 'file' or 'ssm'")


def parse_config(text: str) -> dict[str, Any]:
    """Validate a TOML config and return a plain dict. Raises ConfigError."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"config is not valid TOML: {exc}") from exc

    guard = raw.get("guard") or {}
    name = str(_require(guard, "name", "guard"))
    if not NAME_RE.fullmatch(name):
        raise ConfigError("guard.name may use letters, digits, '.', '_' and '-'")

    path = str(_require(guard, "customer_path", "guard"))
    if not CUSTOMER_PATH_RE.fullmatch(path):
        raise ConfigError(
            f"guard.customer_path must be one folder under {CUSTOMER_ROOT}, "
            f"like {CUSTOMER_ROOT}example/ (got {path!r})"
        )

    tag = guard.get("customer_tag")
    if tag is not None and not NAME_RE.fullmatch(str(tag)):
        raise ConfigError("guard.customer_tag may use letters, digits, '.', '_', '-'")

    stop_policy_arn = guard.get("stop_policy_arn")
    if stop_policy_arn is not None and not POLICY_ARN_RE.fullmatch(str(stop_policy_arn)):
        raise ConfigError("guard.stop_policy_arn must be a customer managed policy ARN")

    mode = str(guard.get("mode", "dry-run"))
    if mode not in ("dry-run", "enforce"):
        raise ConfigError("guard.mode must be 'dry-run' or 'enforce'")

    cap = _usd(_require(guard, "cap_usd", "guard"), "guard.cap_usd")
    stop_at = _usd(guard.get("stop_at_usd", cap), "guard.stop_at_usd")
    window_end = guard.get("window_end")
    limits = _check_limits(
        {
            "cap_usd": cap,
            "stop_at_usd": stop_at,
            "window_start": _parse_time(
                _require(guard, "window_start", "guard"), "guard.window_start"
            ),
            "window_end": None
            if window_end is None
            else _parse_time(window_end, "guard.window_end"),
            "refresh": _refresh(guard.get("refresh"), "guard.refresh"),
            "alert_at_fraction": _fraction(
                guard.get("alert_at_fraction", "0.8"), "guard.alert_at_fraction"
            ),
            "alert_usd_per_hour": None
            if guard.get("alert_usd_per_hour") is None
            else _usd(guard["alert_usd_per_hour"], "guard.alert_usd_per_hour"),
        },
        "guard",
    )
    auto_resume = guard.get("auto_resume", False)
    if not isinstance(auto_resume, bool):
        raise ConfigError("guard.auto_resume must be true or false")

    bucket_minutes = int(guard.get("bucket_minutes", 5))
    if bucket_minutes not in (1, 5, 10, 15, 30, 60):
        raise ConfigError("guard.bucket_minutes must be 1, 5, 10, 15, 30 or 60")
    settle_lag = int(guard.get("settle_lag_minutes", 10))
    fail_closed = int(guard.get("fail_closed_minutes", 15))
    if settle_lag < 1 or fail_closed < 0:
        raise ConfigError(
            "guard.settle_lag_minutes must be 1 or more and "
            "guard.fail_closed_minutes zero or more"
        )

    log_groups = []
    for index, entry in enumerate(guard.get("log_groups") or []):
        where = f"guard.log_groups[{index}]"
        region = str(_require(entry, "region", where))
        group = str(_require(entry, "name", where))
        if not NAME_RE.fullmatch(region) or not LOG_GROUP_RE.fullmatch(group):
            raise ConfigError(f"{where} has an invalid region or log group name")
        log_groups.append({"region": region, "name": group})
    if not log_groups:
        raise ConfigError("guard.log_groups needs at least one region and log group")

    # Optional: a rate per model that replaces the AWS Price List rate in
    # every region and routing, for a model with a negotiated price.
    prices: dict[str, dict[str, Decimal]] = {}
    for model, rates in (raw.get("prices") or {}).items():
        where = f"prices.{model}"
        write = _usd(_require(rates, "cache_write", where), f"{where}.cache_write")
        prices[str(model)] = {
            "input": _usd(_require(rates, "input", where), f"{where}.input"),
            "output": _usd(_require(rates, "output", where), f"{where}.output"),
            "cache_read": _usd(_require(rates, "cache_read", where), f"{where}.cache_read"),
            "cache_write_5m": write,
            "cache_write_1h": _usd(
                rates.get("cache_write_1h", write), f"{where}.cache_write_1h"
            ),
        }
        if prices[str(model)]["input"] <= 0 or prices[str(model)]["output"] <= 0:
            # A zero price would count that model's spend as nothing.
            raise ConfigError(f"{where} needs input and output above zero")
    long_context = int(guard.get("long_context_tokens", 200_000))
    if long_context < 1:
        raise ConfigError("guard.long_context_tokens must be 1 or more")

    state_cfg = _store(raw.get("state") or {}, "state")
    limits_store = _store(raw["limits"], "limits") if raw.get("limits") else None

    heartbeat = raw.get("heartbeat") or None
    heartbeat_cfg = None
    if heartbeat:
        heartbeat_cfg = {
            "namespace": str(_require(heartbeat, "namespace", "heartbeat")),
            "region": str(_require(heartbeat, "region", "heartbeat")),
        }

    return {
        "name": name,
        "customer_path": path,
        "customer_tag": str(tag) if tag is not None else None,
        "mode": mode,
        "stop_policy_arn": str(stop_policy_arn) if stop_policy_arn else None,
        **limits,
        "auto_resume": auto_resume,
        "limits_store": limits_store,
        "bucket_seconds": bucket_minutes * 60,
        "settle_lag_seconds": settle_lag * 60,
        "fail_closed_seconds": fail_closed * 60,
        "iam_region": str(guard.get("iam_region", "us-east-1")),
        "log_groups": log_groups,
        "prices": prices,
        "long_context_tokens": long_context,
        "state": state_cfg,
        "heartbeat": heartbeat_cfg,
    }


# --------------------------------------------------------------------------
# AWS adapters
# --------------------------------------------------------------------------


def _kebab(operation: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "-", operation).lower()


def _snake(operation: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", operation).lower()


def cli_aws(
    service: str, operation: str, region: str | None, params: dict[str, Any]
) -> dict[str, Any]:
    """Call AWS through the installed AWS CLI (local runs)."""
    command = [
        "aws",
        service,
        _kebab(operation),
        "--cli-input-json",
        json.dumps(params),
        "--no-paginate",
        "--output",
        "json",
    ]
    if region:
        command.extend(["--region", region])
    env = dict(os.environ)
    env["AWS_PAGER"] = ""
    result = subprocess.run(
        command, check=False, capture_output=True, text=True, env=env
    )
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        message = detail[-1] if detail else f"AWS CLI exited {result.returncode}"
        raise RuntimeError(f"{service} {operation}: {message}")
    return json.loads(result.stdout or "{}")


def boto3_aws(
    service: str, operation: str, region: str | None, params: dict[str, Any]
) -> dict[str, Any]:
    """Call AWS through boto3 (Lambda)."""
    import boto3  # noqa: PLC0415 - only present where boto3 is installed

    client = boto3.client(service, region_name=region)
    return getattr(client, _snake(operation))(**params)


# --------------------------------------------------------------------------
# Who counts: IAM users under the customer path
# --------------------------------------------------------------------------


def list_customer_users(cfg: dict[str, Any], aws: Aws) -> list[dict[str, Any]]:
    """IAM users under the customer path (and with the customer tag, if set)."""
    users: list[dict[str, Any]] = []
    params: dict[str, Any] = {"PathPrefix": cfg["customer_path"]}
    while True:
        page = aws("iam", "ListUsers", cfg["iam_region"], params)
        users.extend(page.get("Users") or [])
        if not page.get("IsTruncated"):
            break
        params = {"PathPrefix": cfg["customer_path"], "Marker": page["Marker"]}

    selected = []
    for user in users:
        # Never trust the listing alone: re-check the path of every user.
        if not str(user.get("Path", "")).startswith(cfg["customer_path"]):
            raise MeasurementError(
                f"IAM returned a user outside {cfg['customer_path']}; refusing to go on"
            )
        if cfg["customer_tag"] is not None:
            tags = aws(
                "iam", "ListUserTags", cfg["iam_region"], {"UserName": user["UserName"]}
            ).get("Tags") or []
            values = {t["Key"]: t["Value"] for t in tags}
            if values.get("customer") != cfg["customer_tag"]:
                continue
        selected.append({"UserName": user["UserName"], "Arn": user["Arn"]})
    return selected


# --------------------------------------------------------------------------
# Measuring: token counts from invocation logs
# --------------------------------------------------------------------------


def _query_string(cfg: dict[str, Any]) -> str:
    # customer_path is validated against CUSTOMER_PATH_RE, so it is safe to embed.
    minutes = cfg["bucket_seconds"] // 60
    usage = "output.outputBodyJson.usage"
    return (
        "fields identity.arn as principal, modelId,"
        " coalesce(input.inputTokenCount, 0) as inTok,"
        " coalesce(output.outputTokenCount, 0) as outTok,"
        # The log's own cache counts are missing on many records (70% of one
        # model's cache reads on a checked day), so fall back to the usage in
        # the response body. Checked against billed usage: see SPEND_GUARD.md.
        " coalesce(input.cacheReadInputTokenCount,"
        f" {usage}.cache_read_input_tokens, 0) as crTok,"
        " coalesce(input.cacheWriteInputTokenCount,"
        f" {usage}.cache_creation_input_tokens, 0) as cwTok,"
        f" coalesce({usage}.cache_creation.ephemeral_5m_input_tokens, 0) as w5Tok,"
        f" coalesce({usage}.cache_creation.ephemeral_1h_input_tokens, 0) as w1Tok"
        # 1 for a call whose prompt is long enough for long-context prices.
        " | fields least(floor((inTok + crTok + cwTok) / "
        f"{cfg['long_context_tokens'] + 1}), 1) as longCtx"
        f" | filter principal like ':user{cfg['customer_path']}'"
        " | stats count(*) as calls, sum(inTok) as inputTokens,"
        " sum(outTok) as outputTokens, sum(crTok) as cacheReadTokens,"
        " sum(cwTok) as cacheWriteTokens, sum(w5Tok) as cacheWrite5mTokens,"
        " sum(w1Tok) as cacheWrite1hTokens"
        f" by principal, modelId, longCtx, bin({minutes}m) as bucket"
        f" | limit {QUERY_ROW_LIMIT}"
    )


def _bucket_epoch(value: str) -> int:
    # Logs Insights prints bin() as "2026-09-05 06:00:00.000" in UTC.
    parsed = dt.datetime.strptime(value[:19], "%Y-%m-%d %H:%M:%S")
    return int(parsed.replace(tzinfo=dt.timezone.utc).timestamp())


def _int(value: Any) -> int:
    if value in (None, ""):
        return 0
    return int(Decimal(str(value)))


def run_log_query(
    cfg: dict[str, Any],
    aws: Aws,
    group: dict[str, str],
    start: int,
    end: int,
    sleep: Callable[[float], None],
    timeout_seconds: int = 90,
) -> list[dict[str, Any]]:
    """Token rows for one log group and time range, both ends in epoch seconds."""
    started = aws(
        "logs",
        "StartQuery",
        group["region"],
        {
            "logGroupName": group["name"],
            "startTime": start,
            "endTime": end,
            "queryString": _query_string(cfg),
            "limit": QUERY_ROW_LIMIT,
        },
    )
    query_id = started["queryId"]
    waited = 0.0
    while True:
        result = aws("logs", "GetQueryResults", group["region"], {"queryId": query_id})
        status = result.get("status")
        if status == "Complete":
            break
        if status in ("Failed", "Cancelled", "Timeout", "Unknown"):
            raise MeasurementError(
                f"log query {status} in {group['region']} {group['name']}"
            )
        if waited >= timeout_seconds:
            raise MeasurementError(
                f"log query not finished after {timeout_seconds}s in {group['region']}"
            )
        sleep(2)
        waited += 2

    results = result.get("results") or []
    if len(results) >= QUERY_ROW_LIMIT:
        # A full page may have dropped rows. Never undercount silently.
        raise MeasurementError(
            f"log query returned {len(results)} rows (the limit) in {group['region']}"
        )
    rows = []
    for fields in results:
        row = {f["field"]: f.get("value") for f in fields}
        if not row.get("principal") or not row.get("modelId") or not row.get("bucket"):
            raise MeasurementError("log query row is missing principal, model or bucket")
        rows.append(
            {
                "principal": row["principal"],
                "model": usage_key(
                    row["modelId"], group["region"], _int(row.get("longCtx")) > 0
                ),
                "bucket": _bucket_epoch(row["bucket"]),
                "tokens": [_int(row.get(column)) for column in QUERY_COLUMNS],
            }
        )
    return rows


def normalize_model(model_id: str) -> str:
    """'arn:...:inference-profile/global.anthropic.claude-x' -> 'anthropic.claude-x'.

    Drops the ARN, a routing prefix (global., us., eu., apac. ...) and a
    trailing version such as '-20260101-v1:0', so one price entry covers every
    way the same model is addressed.
    """
    name = model_id.rsplit("/", 1)[-1]
    name = re.sub(r"^(global|us|eu|apac|au|jp|ca|us-gov)\.", "", name)
    name = re.sub(r"(-\d{8})?(-v\d+)?(:\d+)*(:[0-9a-z]+)?$", "", name)
    return name


def usage_key(model_id: str, log_region: str, long_context: bool) -> str:
    """What decides the price of a call: 'region|routing|model|long'.

    The region is the one in the model ARN (where the call was made), else
    the log group's. Routing is 'global' for a global.* inference profile and
    'regional' for everything else (in-region, or us./eu./apac. profiles).
    """
    match = re.match(r"^arn:aws[a-z-]*:bedrock:([a-z0-9-]+):", model_id)
    region = match.group(1) if match else log_region
    last = model_id.rsplit("/", 1)[-1]
    routing = "global" if last.startswith("global.") else "regional"
    return f"{region}|{routing}|{normalize_model(model_id)}|{1 if long_context else 0}"


def _add(totals: dict[str, list[int]], model: str, tokens: list[int]) -> None:
    current = totals.setdefault(model, [0] * TOKEN_COUNTS)
    for index, value in enumerate(tokens):
        current[index] += value


def measure(
    cfg: dict[str, Any],
    aws: Aws,
    state: dict[str, Any],
    users: list[dict[str, Any]],
    now: int,
    sleep: Callable[[float], None],
) -> dict[str, Any]:
    """Token totals since the window start, and the state to save afterwards.

    Buckets older than ``now - settle_lag`` are settled: added to the saved
    totals once and not queried again. Newer buckets are re-read every run,
    because their log records may still be arriving.
    """
    bucket = cfg["bucket_seconds"]
    floor = lambda t: t - (t % bucket)  # noqa: E731

    settled: dict[str, list[int]] = {
        model: list(tokens) for model, tokens in (state.get("settled") or {}).items()
    }
    settled_through = max(int(state.get("settled_through") or 0), cfg["window_start"])
    new_settled_through = max(floor(now - cfg["settle_lag_seconds"]), settled_through)

    counted_arns = {user["Arn"] for user in users}
    path_marker = f":user{cfg['customer_path']}"
    provisional: dict[str, list[int]] = {}
    by_user: dict[str, list[int]] = {}
    unknown_principals: set[str] = set()

    # Split the range so a long catch-up cannot overflow the row limit.
    edges = [settled_through]
    while edges[-1] + CATCH_UP_CHUNK_SECONDS < new_settled_through:
        edges.append(floor(edges[-1] + CATCH_UP_CHUNK_SECONDS))
    if edges[-1] < new_settled_through:
        edges.append(new_settled_through)
    edges.append(now + 1)

    for chunk_start, chunk_end in zip(edges, edges[1:]):
        last_chunk = chunk_end == edges[-1]
        for group in cfg["log_groups"]:
            for row in run_log_query(
                cfg, aws, group, chunk_start, min(chunk_end, now), sleep
            ):
                # A bucket belongs to exactly one chunk, so the inclusive end
                # of one query never counts a record twice.
                if row["bucket"] < floor(chunk_start):
                    continue
                if not last_chunk and row["bucket"] >= chunk_end:
                    continue
                if row["bucket"] < cfg["window_start"] - bucket:
                    continue
                if path_marker not in row["principal"]:
                    continue
                if row["principal"] not in counted_arns:
                    if cfg["customer_tag"] is not None:
                        # A user under the path that is deleted, or carries
                        # another customer's tag. Deleted users cannot be told
                        # apart from here, so name them and leave them out.
                        unknown_principals.add(row["principal"].rsplit("/", 1)[-1])
                        continue
                target = settled if row["bucket"] < new_settled_through else provisional
                _add(target, row["model"], row["tokens"])
                if row["bucket"] >= new_settled_through:
                    _add(by_user, row["principal"].rsplit("/", 1)[-1], row["tokens"])

    totals: dict[str, list[int]] = {m: list(t) for m, t in settled.items()}
    for model, tokens in provisional.items():
        _add(totals, model, tokens)

    return {
        "totals": totals,
        "settled": settled,
        "settled_through": new_settled_through,
        "recent_by_user": by_user,
        "uncounted_principals": sorted(unknown_principals),
        "queries": (len(edges) - 1) * len(cfg["log_groups"]),
    }


# --------------------------------------------------------------------------
# Pricing
# --------------------------------------------------------------------------


def price_list_name(model: str) -> str | None:
    """'anthropic.claude-opus-4-8' -> 'Claude Opus 4.8', the AWS Price List name."""
    prefix = "anthropic.claude-"
    if not model.startswith(prefix):
        return None
    parts = model[len(prefix):].split("-")
    numbers = [p for p in parts if p.isdigit()]
    words = [p.title() for p in parts if not p.isdigit()]
    if not words:
        return None
    if parts[0].isdigit():  # claude-3-5-sonnet -> Claude 3.5 Sonnet
        return f"Claude {'.'.join(numbers)} {' '.join(words)}"
    if numbers and parts[1:] == numbers:  # claude-opus-4-8 -> Claude Opus 4.8
        return f"Claude {words[0]} {'.'.join(numbers)}"
    return "Claude " + " ".join(p.title() for p in parts)  # claude-mythos-preview


def _rate_slot(usagetype: str) -> tuple[str, str, str] | None:
    """(routing, long, kind) for an on-demand token usage type, else None.

    Two spellings exist: 'USE1_cache_write_tokens_1h_global_standard-Units'
    and the older 'CacheWrite1hInputTokenCount_Global-Units'.
    """
    name = usagetype.rsplit(":", 1)[-1].lower()
    if re.search(r"batch|flex|priority|reserved|tpm|provisioned|latency|custom", name):
        return None
    if re.search(r"cache_?read", name):
        kind = "cache_read"
    elif re.search(r"cache_?write(_?tokens)?_?1h", name):
        kind = "cache_write_1h"
    elif re.search(r"cache_?write", name):
        kind = "cache_write_5m"
    elif "input" in name:
        kind = "input"
    elif "output" in name:
        kind = "output"
    else:
        return None
    routing = "global" if "global" in name else "regional"
    long = "1" if re.search(r"long_?ctx|long_?context", name) else "0"
    return routing, long, kind


# (price list name, region) -> (fetched at, {routing: {long: {kind: USD per 1M}}})
_PRICE_CACHE: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}


def list_prices(aws: Aws, name: str, region: str, now: int) -> dict[str, Any]:
    """On-demand token prices of one model in one region from the AWS Price
    List, kept for PRICE_CACHE_SECONDS. Empty when AWS lists none. If the
    Price List cannot be read, an older copy is used when there is one."""
    cached = _PRICE_CACHE.get((name, region))
    if cached and now - cached[0] < PRICE_CACHE_SECONDS:
        return cached[1]
    book: dict[str, Any] = {}
    params: dict[str, Any] = {
        "ServiceCode": PRICE_SERVICE,
        "Filters": [
            {"Type": "TERM_MATCH", "Field": "model", "Value": name},
            {"Type": "TERM_MATCH", "Field": "regionCode", "Value": region},
        ],
        "FormatVersion": "aws_v1",
        "MaxResults": 100,
    }
    try:
        while True:
            page = aws("pricing", "GetProducts", PRICE_API_REGION, params)
            for item in page.get("PriceList") or []:
                product = json.loads(item) if isinstance(item, str) else item
                slot = _rate_slot(product["product"]["attributes"].get("usagetype", ""))
                if slot is None:
                    continue
                routing, long, kind = slot
                for term in (product.get("terms") or {}).get("OnDemand", {}).values():
                    for dimension in term.get("priceDimensions", {}).values():
                        rate = Decimal(str(dimension["pricePerUnit"]["USD"]))
                        if dimension.get("unit", "").lower() not in ("1m tokens", "units"):
                            continue
                        tier = book.setdefault(routing, {}).setdefault(long, {})
                        # Two entries for one slot: keep the higher.
                        tier[kind] = max(rate, tier.get(kind, rate))
            token = page.get("NextToken")
            if not token:
                break
            params = {**params, "NextToken": token}
    except Exception:
        if cached:
            return cached[1]
        raise
    _PRICE_CACHE[(name, region)] = (now, book)
    return book


def _complete(rates: dict[str, Decimal]) -> dict[str, Decimal] | None:
    """Fill a missing cache price from the input price (never lower than
    any cache price AWS lists). None without both input and output."""
    if "input" not in rates or "output" not in rates:
        return None
    filled = dict(rates)
    filled.setdefault("cache_read", rates["input"])
    filled.setdefault("cache_write_5m", rates["input"] * Decimal("1.25"))
    filled.setdefault("cache_write_1h", max(rates["input"] * 2, filled["cache_write_5m"]))
    return filled


def rates_for(
    cfg: dict[str, Any], aws: Aws, key: str, now: int
) -> tuple[dict[str, Decimal] | None, str]:
    """Rates (USD per 1M tokens) for one usage key, and where they came from."""
    region, routing, model, long = key.split("|")
    if model in cfg["prices"]:
        return cfg["prices"][model], "config"
    name = price_list_name(model)
    if name is None:
        return None, "none"
    book = list_prices(aws, name, region, now)
    source = "price-list"
    tiers = book.get(routing)
    if tiers is None and routing == "regional" and "global" in book:
        tiers = {
            tier: {kind: rate * REGIONAL_MARKUP for kind, rate in rates.items()}
            for tier, rates in book["global"].items()
        }
        source = "price-list, global + 10%"
    elif tiers is None and book:
        tiers = next(iter(book.values()))
        source = "price-list, other routing"
    if not tiers:
        return None, "none"
    normal = _complete(tiers.get("0") or {})
    if long == "1" and tiers.get("1"):
        rates = dict(tiers["1"])
        if normal:
            # A long-context kind AWS does not list: the normal price, raised
            # by the long-context input markup.
            markup = rates["input"] / normal["input"] if "input" in rates else Decimal(1)
            for kind, rate in normal.items():
                rates.setdefault(kind, rate * markup)
        return _complete(rates), source
    if long == "1":
        source += ", no long-context price"
    return normal, source


def _cost(tokens: list[int], rates: dict[str, Decimal]) -> Decimal:
    inp, out, read, write, write_5m, write_1h = tokens
    # Cache writes the log does not split are charged at the 1-hour rate.
    unsplit = max(write - write_5m - write_1h, 0)
    return (
        Decimal(inp) * rates["input"]
        + Decimal(out) * rates["output"]
        + Decimal(read) * rates["cache_read"]
        + Decimal(write_5m) * rates["cache_write_5m"]
        + Decimal(write_1h + unsplit) * rates["cache_write_1h"]
    ) / MILLION


def price_tokens(
    cfg: dict[str, Any], aws: Aws, totals: dict[str, list[int]], now: int
) -> tuple[Decimal, dict[str, Decimal], list[str], dict[str, str]]:
    """USD for the token totals, priced per usage key.

    A model with no price anywhere is charged the highest rate of any model
    priced this run, so a missing price can only stop the customer early,
    never late. Raises MeasurementError when nothing at all can be priced.
    """
    priced: dict[str, dict[str, Decimal]] = {}
    sources: dict[str, str] = {}
    for key in sorted(totals):
        rates, source = rates_for(cfg, aws, key, now)
        sources[key] = source
        if rates is not None:
            priced[key] = rates
    known = list(priced.values()) + list(cfg["prices"].values())
    unpriced = sorted(
        {key.split("|")[2] for key in totals if key not in priced and any(totals[key])}
    )
    if unpriced and not known:
        raise MeasurementError("no price for " + ", ".join(unpriced) + " and none to fall back on")
    highest = {kind: max(r[kind] for r in known) for kind in RATE_KINDS} if known else {}

    total = Decimal(0)
    by_model: dict[str, Decimal] = {}
    for key, tokens in sorted(totals.items()):
        rates = priced.get(key)
        if rates is None:
            if not any(tokens):
                continue
            rates = highest
            sources[key] = "highest rate (no price)"
        cost = _cost(tokens, rates)
        model = key.split("|")[2]
        by_model[model] = by_model.get(model, Decimal(0)) + cost
        total += cost
    return total, by_model, unpriced, sources


def tokens_by_model(totals: dict[str, list[int]]) -> dict[str, list[int]]:
    """Input, output, cache read and cache write tokens per model, for reports."""
    out: dict[str, list[int]] = {}
    for key, tokens in totals.items():
        current = out.setdefault(key.split("|")[2], [0, 0, 0, 0])
        for index in range(4):
            current[index] += tokens[index]
    return out


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


def _empty_state(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "v": STATE_VERSION,
        "name": cfg["name"],
        "window_start": cfg["window_start"],
        "settled_through": cfg["window_start"],
        "settled": {},
        "failing_since": None,
        "stopped": None,
        "limits": None,
    }


def _read_store(store: dict[str, str], aws: Aws) -> str:
    """Text of a file or SSM parameter. A missing one reads as empty."""
    if store["backend"] == "file":
        path = Path(store["path"]).expanduser()
        return path.read_text(encoding="utf-8") if path.is_file() else ""
    try:
        return aws(
            "ssm", "GetParameter", store["region"], {"Name": store["parameter"]}
        )["Parameter"]["Value"]
    except Exception as exc:  # noqa: BLE001
        if "ParameterNotFound" not in f"{type(exc).__name__} {exc}":
            raise
        return ""


def read_saved(cfg: dict[str, Any], aws: Aws) -> dict[str, Any]:
    """What the last run saved, as it is. Empty when nothing was saved."""
    text = _read_store(cfg["state"], aws).strip()
    if not text or text == "{}":
        return {}
    saved = json.loads(text)
    return saved if isinstance(saved, dict) else {}


def fit_state(cfg: dict[str, Any], saved: dict[str, Any]) -> dict[str, Any]:
    """The saved state if it belongs to this guard and this quota period,
    otherwise a fresh one. Totals are only a cache: a fresh state makes the
    next measurement read the whole period again."""
    if (
        saved.get("v") == STATE_VERSION
        and saved.get("name") == cfg["name"]
        and saved.get("window_start") == cfg["window_start"]
    ):
        return saved
    # Another guard's state, or the period moved (refresh, or a changed
    # window): start the count again, but keep what is known about failing
    # and stopping.
    fresh = _empty_state(cfg)
    if saved.get("name") == cfg["name"]:
        fresh["failing_since"] = saved.get("failing_since")
        fresh["stopped"] = saved.get("stopped")
    return fresh


def load_state(cfg: dict[str, Any], aws: Aws) -> dict[str, Any]:
    return fit_state(cfg, read_saved(cfg, aws))


def effective_config(
    base: dict[str, Any],
    aws: Aws,
    saved: dict[str, Any],
    now: int,
    warnings: list[str],
) -> dict[str, Any]:
    """The config for this run: deployed limits, the run-time override laid
    over them, and ``window_start`` moved to the start of the current quota
    period.

    An override that cannot be read or is not valid never loosens or tightens
    anything by accident: the last override that was accepted stays in force
    (the deployed limits if there was none), and the report says so.
    """
    override: Any = None
    source = "config"
    limits_ok = True
    if base["limits_store"]:
        try:
            text = _read_store(base["limits_store"], aws).strip()
            override = json.loads(text) if text and text != "{}" else None
            limits = merge_limits(base, override)
            source = "override" if override else "config"
        except Exception as exc:  # noqa: BLE001
            limits_ok = False
            override = saved.get("limits") if saved.get("name") == base["name"] else None
            try:
                limits = merge_limits(base, override)
            except ConfigError:
                override = None
                limits = merge_limits(base, None)
            source = "last accepted override" if override else "config"
            warnings.append(f"limits override not applied, using {source}: {exc}"[:300])
    else:
        limits = merge_limits(base, None)

    cfg = {**base, **limits}
    cfg["limits"] = override or None
    cfg["limits_source"] = source
    cfg["limits_ok"] = limits_ok
    cfg["window_start"], cfg["period_end"] = current_period(
        cfg["window_start"], cfg["refresh"], now
    )
    return cfg


def save_state(cfg: dict[str, Any], aws: Aws, state: dict[str, Any]) -> None:
    text = json.dumps(state, separators=(",", ":"), sort_keys=True)
    backend = cfg["state"]
    if backend["backend"] == "file":
        path = Path(backend["path"]).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
        return
    if len(text) > SSM_STATE_LIMIT:
        raise RuntimeError(f"state is {len(text)} characters, above the SSM limit")
    aws(
        "ssm",
        "PutParameter",
        backend["region"],
        {"Name": backend["parameter"], "Value": text, "Type": "String", "Overwrite": True},
    )


# --------------------------------------------------------------------------
# Stopping
# --------------------------------------------------------------------------


def _mask(identifier: str) -> str:
    return identifier if len(identifier) <= 8 else f"{identifier[:4]}...{identifier[-4:]}"


def stop_customer(
    cfg: dict[str, Any], aws: Aws, users: list[dict[str, Any]], enforce: bool
) -> list[dict[str, Any]]:
    """Switch every credential of every customer user off, and attach the
    deny policy when one is configured.

    Switching a credential to Inactive is the stop. ``stop_policy_arn`` (a
    managed policy that denies bedrock:*) is the second lock: it also covers a
    credential created later. The guard attaches a named policy and never
    writes policy text, so its role cannot be used to grant anything.
    Nothing is deleted, so a person can undo it.
    """
    region = cfg["iam_region"]
    path_marker = f":user{cfg['customer_path']}"
    actions: list[dict[str, Any]] = []

    def act(user: str, what: str, target: str, operation: str, params: dict[str, Any],
            ref: list[str] | None = None):
        entry = {"user": user, "action": what, "target": target, "done": False}
        actions.append(entry)
        if not enforce:
            return
        try:
            aws("iam", operation, region, params)
            entry["done"] = True
            if ref:
                # Kept out of the report: run_guard moves it into the state.
                entry["_ref"] = ref
        except Exception as exc:  # noqa: BLE001 - keep stopping the others
            entry["error"] = str(exc)[:200]

    for user in users:
        name = user["UserName"]
        if path_marker not in user["Arn"]:
            raise RuntimeError(f"refusing to stop a user outside {cfg['customer_path']}")
        if cfg["stop_policy_arn"]:
            act(
                name,
                "attach-deny-policy",
                cfg["stop_policy_arn"].rsplit("/", 1)[-1],
                "AttachUserPolicy",
                {"UserName": name, "PolicyArn": cfg["stop_policy_arn"]},
            )
        try:
            keys = aws("iam", "ListAccessKeys", region, {"UserName": name}).get(
                "AccessKeyMetadata"
            ) or []
            bearer = aws(
                "iam",
                "ListServiceSpecificCredentials",
                region,
                {"UserName": name, "ServiceName": BEDROCK_SERVICE_NAME},
            ).get("ServiceSpecificCredentials") or []
        except Exception as exc:  # noqa: BLE001
            actions.append(
                {"user": name, "action": "list-credentials", "done": False,
                 "error": str(exc)[:200]}
            )
            continue
        for key in keys:
            if key.get("Status") == "Active":
                act(
                    name,
                    "deactivate-access-key",
                    _mask(key["AccessKeyId"]),
                    "UpdateAccessKey",
                    {"UserName": name, "AccessKeyId": key["AccessKeyId"],
                     "Status": "Inactive"},
                    [name, "k", key["AccessKeyId"]],
                )
        for credential in bearer:
            if credential.get("Status") == "Active":
                identifier = credential["ServiceSpecificCredentialId"]
                act(
                    name,
                    "deactivate-bearer-key",
                    _mask(identifier),
                    "UpdateServiceSpecificCredential",
                    {"UserName": name, "ServiceSpecificCredentialId": identifier,
                     "Status": "Inactive"},
                    [name, "b", identifier],
                )
    return actions


def resume_customer(
    cfg: dict[str, Any],
    aws: Aws,
    users: list[dict[str, Any]],
    stopped: dict[str, Any],
    enforce: bool,
) -> list[dict[str, Any]]:
    """Undo the guard's own stop: detach the deny policy and switch back on
    exactly the credentials the guard switched off (``stopped["disabled"]``).
    A credential that was already off before the stop, or that a person
    switched off, is left alone."""
    region = cfg["iam_region"]
    path_marker = f":user{cfg['customer_path']}"
    present = {user["UserName"] for user in users}
    actions: list[dict[str, Any]] = []

    def act(user: str, what: str, target: str, operation: str, params: dict[str, Any]):
        entry = {"user": user, "action": what, "target": target, "done": False}
        actions.append(entry)
        if not enforce:
            return
        try:
            aws("iam", operation, region, params)
            entry["done"] = True
        except Exception as exc:  # noqa: BLE001 - keep going with the others
            if "NoSuchEntity" in f"{type(exc).__name__} {exc}":
                # Already detached, or the credential was deleted: nothing to undo.
                entry["done"] = True
            else:
                entry["error"] = str(exc)[:200]

    for user in users:
        if path_marker not in user["Arn"]:
            raise RuntimeError(f"refusing to resume a user outside {cfg['customer_path']}")
        if cfg["stop_policy_arn"]:
            act(
                user["UserName"],
                "detach-deny-policy",
                cfg["stop_policy_arn"].rsplit("/", 1)[-1],
                "DetachUserPolicy",
                {"UserName": user["UserName"], "PolicyArn": cfg["stop_policy_arn"]},
            )
    for name, kind, identifier in stopped.get("disabled") or []:
        if name not in present:
            continue
        if kind == "k":
            act(name, "activate-access-key", _mask(identifier), "UpdateAccessKey",
                {"UserName": name, "AccessKeyId": identifier, "Status": "Active"})
        else:
            act(name, "activate-bearer-key", _mask(identifier),
                "UpdateServiceSpecificCredential",
                {"UserName": name, "ServiceSpecificCredentialId": identifier,
                 "Status": "Active"})
    return actions


# --------------------------------------------------------------------------
# Heartbeat
# --------------------------------------------------------------------------


def send_heartbeat(cfg: dict[str, Any], aws: Aws, report: dict[str, Any]) -> None:
    heartbeat = cfg["heartbeat"]
    if not heartbeat:
        return
    dimensions = [{"Name": "Guard", "Value": cfg["name"]}]
    metrics = [
        ("Heartbeat", 1.0),
        ("MeasurementOk", 1.0 if report["measured"] else 0.0),
        ("StopWanted", 1.0 if report["stop_reason"] else 0.0),
        ("LimitsOk", 1.0 if cfg.get("limits_ok", True) else 0.0),
    ]
    if report["measured"]:
        metrics.append(("UnpricedModels", float(len(report.get("unpriced_models") or []))))
        metrics.append(("UsedFraction", float(report["used_fraction"])))
        metrics.append(("UsdPerHour", float(report["usd_per_hour"])))
        metrics.append(("QuotaAlert", 1.0 if report["quota_alert"] else 0.0))
        metrics.append(("BurnAlert", 1.0 if report["burn_alert"] else 0.0))
    if report["measured"]:
        metrics.append(("SpendUsd", float(report["spend_usd"])))
        metrics.append(("RemainingUsd", float(report["remaining_usd"])))
    aws(
        "cloudwatch",
        "PutMetricData",
        heartbeat["region"],
        {
            "Namespace": heartbeat["namespace"],
            "MetricData": [
                {"MetricName": name, "Dimensions": dimensions, "Value": value}
                for name, value in metrics
            ],
        },
    )


# --------------------------------------------------------------------------
# One run
# --------------------------------------------------------------------------


def run_guard(
    cfg: dict[str, Any],
    aws: Aws,
    *,
    now: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Measure, decide, and (in enforce mode) stop. Returns a report."""
    now = int(time.time()) if now is None else now
    enforce = cfg["mode"] == "enforce"
    warnings: list[str] = []
    iso = lambda t: (  # noqa: E731
        None if t is None else dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()
    )

    state_readable = True
    try:
        saved = read_saved(cfg, aws)
    except Exception as exc:  # noqa: BLE001
        state_readable = False
        saved = {}
        warnings.append(f"state could not be read, counting the whole window: {exc}")
    cfg = effective_config(cfg, aws, saved, now, warnings)
    state = fit_state(cfg, saved)
    state["limits"] = cfg["limits"]
    outside = now < cfg["window_start"] or (
        cfg["window_end"] is not None and now >= cfg["window_end"]
    )

    report: dict[str, Any] = {
        "guard": cfg["name"],
        "mode": cfg["mode"],
        "customer_path": cfg["customer_path"],
        "time": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(),
        "cap_usd": str(cfg["cap_usd"]),
        "stop_at_usd": str(cfg["stop_at_usd"]),
        "limits_source": cfg["limits_source"],
        "period_start": iso(cfg["window_start"]),
        "period_end": iso(cfg["period_end"]),
        "refresh": cfg["refresh"],
        "alert_at_fraction": str(cfg["alert_at_fraction"]),
        "alert_usd_per_hour": None
        if cfg["alert_usd_per_hour"] is None
        else str(cfg["alert_usd_per_hour"]),
        "window_end": iso(cfg["window_end"]),
        "measured": False,
        "stop_reason": None,
        "actions": [],
        "warnings": warnings,
    }

    users: list[dict[str, Any]] | None = None
    try:
        users = list_customer_users(cfg, aws)
        if now < cfg["window_start"]:
            # The window has not opened: nothing to count yet.
            measured = {
                "totals": {}, "settled": {}, "settled_through": cfg["window_start"],
                "recent_by_user": {}, "uncounted_principals": [], "queries": 0,
            }
        else:
            measured = measure(cfg, aws, state, users, now, sleep)
        spend, by_model, unpriced, price_sources = price_tokens(
            cfg, aws, measured["totals"], now
        )
    except Exception as exc:  # noqa: BLE001 - every failure here means "blind"
        report["measurement_error"] = str(exc)[:300]
        failing_since = state.get("failing_since") or now
        state["failing_since"] = failing_since
        blind_seconds = now - failing_since
        report["blind_seconds"] = blind_seconds
        remembered = state_readable
        try:
            save_state(cfg, aws, state)
        except Exception as save_exc:  # noqa: BLE001
            remembered = False
            warnings.append(f"state could not be saved: {save_exc}")
        if blind_seconds >= cfg["fail_closed_seconds"]:
            report["stop_reason"] = "blind"
        elif not remembered:
            # Cannot measure and cannot remember for how long: stop now.
            report["stop_reason"] = "blind"
            warnings.append("stopping now: the guard cannot track how long it is blind")
    else:
        report["measured"] = True
        report["spend_usd"] = str(spend.quantize(Decimal("0.01")))
        report["remaining_usd"] = str((cfg["cap_usd"] - spend).quantize(Decimal("0.01")))
        report["spend_by_model_usd"] = {
            model: str(cost.quantize(Decimal("0.01"))) for model, cost in by_model.items()
        }
        report["tokens_by_model"] = tokens_by_model(measured["totals"])
        report["price_sources"] = price_sources
        report["unpriced_models"] = unpriced
        report["recent_tokens_by_user"] = {
            user: tokens[:4] for user, tokens in measured["recent_by_user"].items()
        }
        report["users"] = len(users)
        report["log_queries"] = measured["queries"]
        if unpriced:
            warnings.append(
                "no price for " + ", ".join(unpriced) + "; charged at the highest rate"
            )
        if measured["uncounted_principals"]:
            warnings.append(
                "not counted (deleted, or another customer's tag): "
                + ", ".join(measured["uncounted_principals"])
            )
        # Spend per hour, from the spend this period an hour ago.
        history = [
            sample for sample in state.get("history") or []
            if now - sample[0] <= BURN_WINDOW_SECONDS + 600
        ]
        earlier = [sample for sample in history if now - sample[0] >= BURN_WINDOW_SECONDS - 120]
        if earlier:
            then, spent_then = earlier[-1]
            hours = Decimal(now - then) / 3600
            burn = max(spend - Decimal(str(spent_then)), Decimal(0)) / hours
        elif history:
            then, spent_then = history[0]
            hours = Decimal(max(now - then, 60)) / 3600
            burn = max(spend - Decimal(str(spent_then)), Decimal(0)) / hours
        else:
            burn = Decimal(0)
        history.append([now, str(spend.quantize(Decimal("0.01")))])
        state["history"] = history[-75:]
        used = spend / cfg["cap_usd"]
        report["used_fraction"] = str(used.quantize(Decimal("0.0001")))
        report["usd_per_hour"] = str(burn.quantize(Decimal("0.01")))
        report["quota_alert"] = used >= cfg["alert_at_fraction"]
        report["burn_alert"] = (
            cfg["alert_usd_per_hour"] is not None and burn >= cfg["alert_usd_per_hour"]
        )
        if spend >= cfg["stop_at_usd"]:
            report["stop_reason"] = "cap"
        elif outside:
            report["stop_reason"] = "outside-window"
        state["settled"] = measured["settled"]
        state["settled_through"] = measured["settled_through"]
        state["failing_since"] = None

    if report["stop_reason"]:
        if users is None:
            try:
                users = list_customer_users(cfg, aws)
            except Exception as exc:  # noqa: BLE001
                users = []
                report["stop_failed"] = f"could not list the customer's users: {exc}"[:300]
        report["actions"] = stop_customer(cfg, aws, users, enforce)
        failed = [a for a in report["actions"] if enforce and not a["done"]]
        if failed:
            report["stop_failed"] = f"{len(failed)} stop action(s) failed"
        if enforce:
            stopped = state.get("stopped") or {"at": now, "reason": report["stop_reason"]}
            disabled = [list(ref) for ref in stopped.get("disabled") or []]
            for action in report["actions"]:
                ref = action.pop("_ref", None)
                if ref and ref not in disabled:
                    disabled.append(ref)
            stopped["disabled"] = disabled
            state["stopped"] = stopped
    elif report["measured"] and state.get("stopped") and cfg["auto_resume"]:
        # Under the stop line and inside the window again (a new period, or
        # the limits were raised): undo the guard's own stop.
        report["actions"] = resume_customer(cfg, aws, users, state["stopped"], enforce)
        if enforce:
            failed = [a for a in report["actions"] if not a["done"]]
            if failed:
                # Stay "stopped" so the next run tries again.
                report["resume_failed"] = f"{len(failed)} resume action(s) failed"
            else:
                state["stopped"] = None
                report["resumed"] = True
    stopped_now = state.get("stopped")
    report["stopped_since"] = (
        {"at": stopped_now.get("at"), "reason": stopped_now.get("reason")}
        if stopped_now
        else None
    )

    if report["measured"] or report["stop_reason"]:
        try:
            save_state(cfg, aws, state)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"state could not be saved: {exc}")

    try:
        send_heartbeat(cfg, aws, report)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"heartbeat could not be sent: {exc}")
    return report


# --------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """AWS Lambda entry point. The config is TOML text in an environment variable."""
    cfg = parse_config(os.environ["BEDROCK_SPEND_GUARD_CONFIG"])
    report = run_guard(cfg, boto3_aws)
    print(json.dumps(report, sort_keys=True))
    if report.get("stop_failed") or report.get("resume_failed"):
        # Surface as a failed invocation so the Lambda error alarm fires.
        raise RuntimeError(report.get("stop_failed") or report["resume_failed"])
    return report


def _write_store(store: dict[str, str], aws: Aws, text: str) -> None:
    if store["backend"] == "file":
        Path(store["path"]).expanduser().write_text(text, encoding="utf-8")
        return
    aws(
        "ssm",
        "PutParameter",
        store["region"],
        {"Name": store["parameter"], "Value": text, "Type": "String", "Overwrite": True},
    )


def _limits_summary(cfg: dict[str, Any], override: dict[str, Any] | None) -> dict[str, Any]:
    merged = merge_limits(cfg, override)
    period = current_period(merged["window_start"], merged["refresh"], int(time.time()))
    iso = lambda t: None if t is None else dt.datetime.fromtimestamp(  # noqa: E731
        t, dt.timezone.utc
    ).isoformat()
    return {
        "override": override or {},
        "cap_usd": str(merged["cap_usd"]),
        "stop_at_usd": str(merged["stop_at_usd"]),
        "refresh": merged["refresh"],
        "window_start": iso(merged["window_start"]),
        "window_end": iso(merged["window_end"]),
        "current_period": [iso(period[0]), iso(period[1])],
        "alert_at_fraction": str(merged["alert_at_fraction"]),
        "alert_usd_per_hour": None
        if merged["alert_usd_per_hour"] is None
        else str(merged["alert_usd_per_hour"]),
    }


def change_limits(cfg: dict[str, Any], aws: Aws, changes: str | None) -> dict[str, Any]:
    """Show the run-time limits, or change some of them. ``changes`` is a JSON
    object with keys from LIMIT_KEYS; it is laid over the current override,
    and a null value removes that key from the override (back to the
    deployed value). Nothing is written unless the result is valid."""
    if not cfg["limits_store"]:
        raise ConfigError("this config has no [limits] store")
    text = _read_store(cfg["limits_store"], aws).strip()
    current = json.loads(text) if text and text != "{}" else {}
    if changes is None:
        return _limits_summary(cfg, current)
    update = json.loads(changes)
    if not isinstance(update, dict) or not update:
        raise ConfigError("--set-limits needs a JSON object, like '{\"cap_usd\": 250000}'")
    proposed = dict(current)
    for key, value in update.items():
        if value is None and key not in ("window_end", "refresh", "alert_usd_per_hour"):
            proposed.pop(key, None)
        else:
            proposed[key] = value
    summary = _limits_summary(cfg, proposed)  # raises ConfigError when invalid
    _write_store(cfg["limits_store"], aws, json.dumps(proposed, sort_keys=True))
    summary["written"] = True
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", required=True, help="path to the guard TOML file")
    parser.add_argument(
        "--enforce",
        action="store_true",
        help="allow the stop. Needs guard.mode = \"enforce\" in the config as well.",
    )
    parser.add_argument(
        "--show-limits", action="store_true", help="print the run-time limits and exit"
    )
    parser.add_argument(
        "--set-limits",
        metavar="JSON",
        help="change run-time limits, e.g. '{\"cap_usd\": 250000, \"refresh\": \"monthly\"}'."
        " The running guard applies them on its next run.",
    )
    args = parser.parse_args(argv)
    try:
        cfg = parse_config(Path(args.config).expanduser().read_text(encoding="utf-8"))
    except (ConfigError, OSError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    if args.show_limits or args.set_limits:
        try:
            print(json.dumps(change_limits(cfg, cli_aws, args.set_limits), indent=2))
        except (ConfigError, ValueError) as exc:
            print(f"limits not changed: {exc}", file=sys.stderr)
            return 2
        return 0
    if cfg["mode"] == "enforce" and not args.enforce:
        # Two switches for a local run, so a copied config cannot stop a customer.
        cfg["mode"] = "dry-run"
    report = run_guard(cfg, cli_aws)
    print(json.dumps(report, indent=2, sort_keys=True))
    if report.get("stop_failed") or report.get("resume_failed"):
        return 3
    return 0 if report["measured"] else 1


if __name__ == "__main__":
    sys.exit(main())
