#!/usr/bin/env python3
"""Stop a customer's direct Bedrock credentials when their spend reaches a cap.

One run measures what the customer's IAM users have spent since the window
start (token counts from Bedrock model invocation logs, priced with the
configured price table), then stops their credentials if either

  * the spend has reached ``stop_at_usd`` (reason ``cap``), or
  * the spend could not be measured for ``fail_closed_minutes`` (reason
    ``blind``).

It never re-enables anything, and it only ever acts on IAM users under one
customer path below ``/bedrock-customers/``. The default mode is ``dry-run``,
which reports what it would do and changes nothing.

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

TOKEN_KINDS = ("input", "output", "cache_read", "cache_write")
# Column names in the log query. "output" alone is a reserved word there.
QUERY_COLUMNS = ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens")
MILLION = Decimal(1_000_000)
QUERY_ROW_LIMIT = 10_000
CATCH_UP_CHUNK_SECONDS = 6 * 3600
STATE_VERSION = 1
# SSM standard parameters hold 4096 characters.
SSM_STATE_LIMIT = 4000


class ConfigError(ValueError):
    """The configuration is unsafe or incomplete. Nothing was touched."""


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
    if cap <= 0 or stop_at <= 0:
        raise ConfigError("guard.cap_usd and guard.stop_at_usd must be above zero")
    if stop_at > cap:
        raise ConfigError("guard.stop_at_usd must not be above guard.cap_usd")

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

    prices: dict[str, dict[str, Decimal]] = {}
    for model, rates in (raw.get("prices") or {}).items():
        prices[str(model)] = {
            kind: _usd(_require(rates, kind, f"prices.{model}"), f"prices.{model}.{kind}")
            for kind in TOKEN_KINDS
        }
    if not prices:
        raise ConfigError("prices needs at least one model")
    for model, rates in prices.items():
        if rates["input"] <= 0 or rates["output"] <= 0:
            # A zero price would count that model's spend as nothing.
            raise ConfigError(f"prices.{model} needs input and output above zero")

    state = raw.get("state") or {}
    backend = str(state.get("backend", "file"))
    if backend == "file":
        state_cfg = {"backend": "file", "path": str(_require(state, "path", "state"))}
    elif backend == "ssm":
        state_cfg = {
            "backend": "ssm",
            "parameter": str(_require(state, "parameter", "state")),
            "region": str(_require(state, "region", "state")),
        }
    else:
        raise ConfigError("state.backend must be 'file' or 'ssm'")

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
        "window_start": _parse_time(
            _require(guard, "window_start", "guard"), "guard.window_start"
        ),
        "cap_usd": cap,
        "stop_at_usd": stop_at,
        "bucket_seconds": bucket_minutes * 60,
        "settle_lag_seconds": settle_lag * 60,
        "fail_closed_seconds": fail_closed * 60,
        "iam_region": str(guard.get("iam_region", "us-east-1")),
        "log_groups": log_groups,
        "prices": prices,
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
    return (
        "fields identity.arn as principal, modelId,"
        " input.inputTokenCount as inTok, output.outputTokenCount as outTok,"
        # The log's own cache-read count is missing on many records (70% of
        # one model's cache reads on a checked day), so fall back to the usage
        # in the response body. Checked against billed usage: see SPEND_GUARD.md.
        " coalesce(input.cacheReadInputTokenCount,"
        " output.outputBodyJson.usage.cache_read_input_tokens, 0) as crTok,"
        " input.cacheWriteInputTokenCount as cwTok"
        f" | filter principal like ':user{cfg['customer_path']}'"
        " | stats count(*) as calls, sum(inTok) as inputTokens,"
        " sum(outTok) as outputTokens, sum(crTok) as cacheReadTokens,"
        " sum(cwTok) as cacheWriteTokens"
        f" by principal, modelId, bin({minutes}m) as bucket"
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
                "model": normalize_model(row["modelId"]),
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


def _add(totals: dict[str, list[int]], model: str, tokens: list[int]) -> None:
    current = totals.setdefault(model, [0, 0, 0, 0])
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


def price_tokens(
    cfg: dict[str, Any], totals: dict[str, list[int]]
) -> tuple[Decimal, dict[str, Decimal], list[str]]:
    """USD for the token totals. A model with no price is charged the highest
    rate in the table for each token kind, so a missing price can only stop
    the customer early, never late."""
    prices = cfg["prices"]
    highest = {kind: max(rates[kind] for rates in prices.values()) for kind in TOKEN_KINDS}
    total = Decimal(0)
    by_model: dict[str, Decimal] = {}
    unpriced: list[str] = []
    for model, tokens in sorted(totals.items()):
        rates = prices.get(model)
        if rates is None:
            rates = highest
            if any(tokens):
                unpriced.append(model)
        cost = sum(
            (Decimal(count) * rates[kind] / MILLION for kind, count in zip(TOKEN_KINDS, tokens)),
            Decimal(0),
        )
        by_model[model] = cost
        total += cost
    return total, by_model, unpriced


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
    }


def load_state(cfg: dict[str, Any], aws: Aws) -> dict[str, Any]:
    """Saved state, or a fresh one. Totals are only a cache: a fresh state makes
    the next measurement read the whole window again."""
    backend = cfg["state"]
    if backend["backend"] == "file":
        path = Path(backend["path"]).expanduser()
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    else:
        try:
            text = aws(
                "ssm", "GetParameter", backend["region"], {"Name": backend["parameter"]}
            )["Parameter"]["Value"]
        except Exception as exc:  # noqa: BLE001
            if "ParameterNotFound" not in f"{type(exc).__name__} {exc}":
                raise
            text = ""
    if not text.strip() or text.strip() == "{}":
        return _empty_state(cfg)
    state = json.loads(text)
    if (
        state.get("v") != STATE_VERSION
        or state.get("name") != cfg["name"]
        or state.get("window_start") != cfg["window_start"]
    ):
        # Another guard's state, or the window moved: start the count again,
        # but keep what is known about failing and stopping.
        fresh = _empty_state(cfg)
        if state.get("name") == cfg["name"]:
            fresh["failing_since"] = state.get("failing_since")
            fresh["stopped"] = state.get("stopped")
        return fresh
    return state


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

    def act(user: str, what: str, target: str, operation: str, params: dict[str, Any]):
        entry = {"user": user, "action": what, "target": target, "done": False}
        actions.append(entry)
        if not enforce:
            return
        try:
            aws("iam", operation, region, params)
            entry["done"] = True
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
                )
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
    ]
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
    report: dict[str, Any] = {
        "guard": cfg["name"],
        "mode": cfg["mode"],
        "customer_path": cfg["customer_path"],
        "time": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(),
        "cap_usd": str(cfg["cap_usd"]),
        "stop_at_usd": str(cfg["stop_at_usd"]),
        "measured": False,
        "stop_reason": None,
        "actions": [],
        "warnings": warnings,
    }

    state_readable = True
    try:
        state = load_state(cfg, aws)
    except Exception as exc:  # noqa: BLE001
        state_readable = False
        state = _empty_state(cfg)
        warnings.append(f"state could not be read, counting the whole window: {exc}")

    users: list[dict[str, Any]] | None = None
    try:
        users = list_customer_users(cfg, aws)
        measured = measure(cfg, aws, state, users, now, sleep)
        spend, by_model, unpriced = price_tokens(cfg, measured["totals"])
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
        report["tokens_by_model"] = measured["totals"]
        report["recent_tokens_by_user"] = measured["recent_by_user"]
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
        if spend >= cfg["stop_at_usd"]:
            report["stop_reason"] = "cap"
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
        if enforce and not state.get("stopped"):
            state["stopped"] = {"at": now, "reason": report["stop_reason"]}
    report["stopped_since"] = state.get("stopped")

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
    if report.get("stop_failed"):
        # Surface as a failed invocation so the Lambda error alarm fires.
        raise RuntimeError(report["stop_failed"])
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", required=True, help="path to the guard TOML file")
    parser.add_argument(
        "--enforce",
        action="store_true",
        help="allow the stop. Needs guard.mode = \"enforce\" in the config as well.",
    )
    args = parser.parse_args(argv)
    try:
        cfg = parse_config(Path(args.config).expanduser().read_text(encoding="utf-8"))
    except (ConfigError, OSError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    if cfg["mode"] == "enforce" and not args.enforce:
        # Two switches for a local run, so a copied config cannot stop a customer.
        cfg["mode"] = "dry-run"
    report = run_guard(cfg, cli_aws)
    print(json.dumps(report, indent=2, sort_keys=True))
    if report.get("stop_failed"):
        return 3
    return 0 if report["measured"] else 1


if __name__ == "__main__":
    sys.exit(main())
