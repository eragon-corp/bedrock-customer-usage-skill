#!/usr/bin/env python3
"""Collect AWS Bedrock and Anthropic workspace cost and optionally alert Slack."""

from __future__ import annotations

import argparse
import datetime as dt
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request


ERAGON_KEYS_API_BASE = "https://api-keys.eragon.ai"
SLACK_API_BASE = "https://slack.com/api"
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

HttpGetJson = Callable[[str, dict[str, str]], dict[str, Any]]
HttpPostJson = Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]]
AwsJson = Callable[[list[str], dict[str, str] | None], dict[str, Any]]


def read_env_file(path: Path) -> dict[str, str]:
    """Read simple KEY=value or export KEY=value files without running a shell."""
    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), 1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, separator, raw_value = line.partition("=")
        name = name.strip()
        if not separator or not ENV_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid env assignment at {path}:{line_number}")
        parts = shlex.split(raw_value, comments=True, posix=True)
        if len(parts) > 1:
            raise ValueError(
                f"quote env values containing spaces at {path}:{line_number}"
            )
        values[name] = parts[0] if parts else ""
    return values


def load_config(config_path: str | None = None) -> Path | None:
    script_dir = Path(__file__).resolve().parent
    explicit = (
        config_path or os.environ.get("BEDROCK_CUSTOMER_USAGE_CONFIG", "").strip()
    )
    candidates = (
        [Path(explicit).expanduser()]
        if explicit
        else [
            Path.cwd() / "bedrock-customer-usage.env",
            Path.home() / ".config" / "bedrock-customer-usage" / "config.env",
            script_dir.parent / "config.env",
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            for name, value in read_env_file(candidate).items():
                os.environ.setdefault(name, value)
            return candidate
    if explicit:
        raise FileNotFoundError(f"config file does not exist: {candidates[0]}")
    return None


def build_aws_env(credential_path: str | None) -> dict[str, str]:
    env = dict(os.environ)
    if credential_path:
        path = Path(credential_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"operator credential file does not exist: {path}")
        env.update(read_env_file(path))
    env["AWS_PAGER"] = ""
    return env


def run_aws_json(args: list[str], env: dict[str, str] | None = None) -> dict[str, Any]:
    command = ["aws", *args]
    if "--output" not in command:
        command.extend(["--output", "json"])
    result = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        message = detail[-1] if detail else f"AWS CLI exited {result.returncode}"
        raise RuntimeError(message)
    try:
        return json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"AWS CLI returned invalid JSON for {' '.join(args[:2])}"
        ) from exc


def _decimal(value: Any, default: str = "0") -> Decimal:
    if value in (None, ""):
        value = default
    return Decimal(str(value))


def _float(value: Decimal | None) -> float | None:
    return float(value) if value is not None else None


def collect_bedrock(
    *,
    account_id: str,
    budget_name: str,
    customer_path: str,
    region: str,
    aws_json: AwsJson = run_aws_json,
    aws_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    warnings: list[str] = []
    budget_response = aws_json(
        [
            "budgets",
            "describe-budget",
            "--account-id",
            account_id,
            "--budget-name",
            budget_name,
        ],
        aws_env,
    )
    budget = budget_response.get("Budget") or {}
    actual = _decimal(
        (budget.get("CalculatedSpend") or {}).get("ActualSpend", {}).get("Amount")
    )
    actual_unit = (
        (budget.get("CalculatedSpend") or {}).get("ActualSpend", {}).get("Unit", "USD")
    )
    limit = _decimal((budget.get("BudgetLimit") or {}).get("Amount"))
    limit_unit = (budget.get("BudgetLimit") or {}).get("Unit", "USD")
    if actual_unit != "USD" or limit_unit != "USD":
        raise ValueError(
            f"Bedrock Budget must use USD, got actual={actual_unit} limit={limit_unit}"
        )
    forecast_raw = (
        (budget.get("CalculatedSpend") or {}).get("ForecastedSpend", {}).get("Amount")
    )
    forecast = _decimal(forecast_raw) if forecast_raw not in (None, "") else None
    percent_used = (actual / limit * Decimal("100")) if limit > 0 else None

    notifications: list[dict[str, Any]] = []
    try:
        response = aws_json(
            [
                "budgets",
                "describe-notifications-for-budget",
                "--account-id",
                account_id,
                "--budget-name",
                budget_name,
            ],
            aws_env,
        )
        for notification in response.get("Notifications") or []:
            notifications.append(
                {
                    "type": notification.get("NotificationType"),
                    "operator": notification.get("ComparisonOperator"),
                    "threshold_percent": notification.get("Threshold"),
                    "state": notification.get("NotificationState"),
                }
            )
    except Exception as exc:  # A missing optional permission must not hide Budget cost.
        warnings.append(f"AWS Budget notifications unavailable: {exc}")

    iam = {
        "path": customer_path,
        "users": None,
        "customers": None,
        "access_keys": None,
        "bearer_credentials": None,
        "credentials_total": None,
        "credentials_active": None,
        "credentials_inactive": None,
    }
    try:
        users_response = aws_json(
            ["iam", "list-users", "--path-prefix", customer_path], aws_env
        )
        users = users_response.get("Users") or []
        access_keys = 0
        access_keys_active = 0
        access_keys_inactive = 0
        bearer_credentials = 0
        active = 0
        inactive = 0
        bearer_inventory_complete = True
        customers: set[str] = set()
        for user in users:
            user_name = user.get("UserName")
            if not user_name:
                continue
            try:
                tags_response = aws_json(
                    ["iam", "list-user-tags", "--user-name", user_name], aws_env
                )
                for tag in tags_response.get("Tags") or []:
                    if tag.get("Key") == "customer" and tag.get("Value"):
                        customers.add(str(tag["Value"]))
            except Exception as exc:
                warnings.append(f"IAM tags unavailable for {user_name}: {exc}")

            keys_response = aws_json(
                ["iam", "list-access-keys", "--user-name", user_name], aws_env
            )
            for key in keys_response.get("AccessKeyMetadata") or []:
                access_keys += 1
                if key.get("Status") == "Active":
                    access_keys_active += 1
                    active += 1
                else:
                    access_keys_inactive += 1
                    inactive += 1

            try:
                if not bearer_inventory_complete:
                    continue
                bearer_response = aws_json(
                    [
                        "iam",
                        "list-service-specific-credentials",
                        "--user-name",
                        user_name,
                        "--service-name",
                        "bedrock.amazonaws.com",
                    ],
                    aws_env,
                )
                for credential in (
                    bearer_response.get("ServiceSpecificCredentials") or []
                ):
                    bearer_credentials += 1
                    if credential.get("Status") == "Active":
                        active += 1
                    else:
                        inactive += 1
            except Exception as exc:
                bearer_inventory_complete = False
                warnings.append(
                    f"Bedrock bearer credential inventory unavailable: {exc}"
                )

        total = access_keys + bearer_credentials if bearer_inventory_complete else None
        iam.update(
            {
                "users": len(users),
                "customers": len(customers),
                "access_keys": access_keys,
                "access_keys_active": access_keys_active,
                "access_keys_inactive": access_keys_inactive,
                "bearer_credentials": (
                    bearer_credentials if bearer_inventory_complete else None
                ),
                "credentials_total": total,
                "credentials_active": active if bearer_inventory_complete else None,
                "credentials_inactive": inactive if bearer_inventory_complete else None,
            }
        )
    except Exception as exc:
        warnings.append(f"AWS IAM inventory unavailable: {exc}")

    return {
        "provider": "aws_bedrock",
        "label": "AWS Bedrock",
        "available": True,
        "region": region,
        "mtd_cost_usd": _float(actual),
        "budget": {
            "name": budget.get("BudgetName") or budget_name,
            "limit_usd": _float(limit),
            "forecast_usd": _float(forecast),
            "percent_used": round(float(percent_used), 2)
            if percent_used is not None
            else None,
        },
        "notifications": notifications,
        "iam": iam,
        "warnings": warnings,
    }


def http_get_json(url: str, headers: dict[str, str]) -> dict[str, Any]:
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body[:500]}") from exc


def http_post_json(
    url: str, headers: dict[str, str], payload: dict[str, Any]
) -> dict[str, Any]:
    request_headers = {**headers, "Content-Type": "application/json; charset=utf-8"}
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=request_headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body[:500]}") from exc


def collect_anthropic(
    *,
    customer_token: str,
    period_start: str,
    period_end: str,
    monthly_budget_usd: float | None = None,
    api_base: str = ERAGON_KEYS_API_BASE,
    http_get_json: HttpGetJson = http_get_json,
) -> dict[str, Any]:
    if not customer_token:
        raise ValueError("ERAGON_CUSTOMER_TOKEN is required")
    headers = {
        "Authorization": f"Bearer {customer_token}",
        "Accept": "application/json",
        "user-agent": "eragon-bedrock-customer-usage/1.0",
    }
    query = urllib.parse.urlencode({"startDate": period_start, "endDate": period_end})
    url = f"{api_base.rstrip('/')}/v1/analytics/workspace-usage/daily?{query}"
    payload = http_get_json(url, headers)

    warnings: list[str] = []
    total_cost = Decimal("0")
    workspace_rollups: dict[str, dict[str, Any]] = {}
    unavailable_snapshots = 0
    for row in payload.get("workspaces") or []:
        workspace_id = str(
            row.get("workspace_id") or row.get("provider_workspace_id") or "unknown"
        )
        rollup = workspace_rollups.setdefault(
            workspace_id,
            {
                "workspace_id": workspace_id,
                "workspace_name": str(row.get("workspace_name") or workspace_id),
                "cost": Decimal("0"),
                "available_days": 0,
                "unavailable_days": 0,
                "api_key_count": 0,
                "active_api_key_count": 0,
            },
        )
        rollup["workspace_name"] = str(
            row.get("workspace_name") or rollup["workspace_name"]
        )
        rollup["api_key_count"] = max(
            int(rollup["api_key_count"]), int(row.get("api_key_count") or 0)
        )
        rollup["active_api_key_count"] = max(
            int(rollup["active_api_key_count"]),
            int(row.get("active_api_key_count") or 0),
        )
        cost = row.get("cost") or {}
        cost_usd = cost.get("cost_usd")
        if cost.get("availability") == "live" and cost_usd is not None:
            currency = cost.get("currency", "USD")
            if currency != "USD":
                raise ValueError(
                    f"Eragon workspace cost API returned unsupported currency: {currency}"
                )
            amount = _decimal(cost_usd)
            total_cost += amount
            rollup["cost"] += amount
            rollup["available_days"] += 1
        else:
            rollup["unavailable_days"] += 1
            unavailable_snapshots += 1

    missing_dates = [str(value) for value in payload.get("missing_dates") or []]
    if missing_dates:
        warnings.append(
            "Eragon workspace cost snapshots missing dates: " + ", ".join(missing_dates)
        )
    if not payload.get("complete") and not missing_dates:
        warnings.append("Eragon workspace cost snapshot range is incomplete.")
    if unavailable_snapshots:
        warnings.append(
            "Anthropic workspace cost unavailable for "
            f"{unavailable_snapshots} workspace-day snapshot(s)."
        )

    data_complete = (
        bool(payload.get("complete"))
        and not missing_dates
        and not unavailable_snapshots
    )
    top_workspaces = [
        {
            "workspace_id": workspace_id,
            "workspace_name": rollup["workspace_name"],
            "cost_usd": _float(rollup["cost"]),
            "available_days": rollup["available_days"],
            "unavailable_days": rollup["unavailable_days"],
            "api_key_count": rollup["api_key_count"],
            "active_api_key_count": rollup["active_api_key_count"],
        }
        for workspace_id, rollup in workspace_rollups.items()
    ]
    top_workspaces.sort(key=lambda item: item["cost_usd"], reverse=True)

    budget_limit = (
        Decimal(str(monthly_budget_usd)) if monthly_budget_usd is not None else None
    )
    budget_percent = (
        total_cost / budget_limit * Decimal("100")
        if budget_limit is not None and budget_limit > 0
        else None
    )
    return {
        "provider": "anthropic",
        "label": "Anthropic Workspace Cost",
        "available": True,
        "source": "eragon_workspace_daily_snapshots",
        "mtd_cost_usd": _float(total_cost),
        "data_complete": data_complete,
        "data_complete_through": payload.get("data_complete_through"),
        "missing_dates": missing_dates,
        "workspace_count": len(workspace_rollups),
        "period": {
            "start_date": payload.get("start_date") or period_start,
            "end_date": payload.get("end_date") or period_end,
        },
        "budget": {
            "limit_usd": _float(budget_limit),
            "percent_used": round(float(budget_percent), 2)
            if budget_percent is not None
            else None,
        },
        "top_workspaces": top_workspaces[:5],
        "warnings": warnings,
    }


def unavailable_snapshot(provider: str, error: str) -> dict[str, Any]:
    label = "AWS Bedrock" if provider == "aws_bedrock" else "Anthropic Workspace Cost"
    return {
        "provider": provider,
        "label": label,
        "available": False,
        "mtd_cost_usd": None,
        "error": error,
        "warnings": [f"{label} unavailable: {error}"],
    }


def _provider_alert(snapshot: dict[str, Any], alert_percent: float) -> bool:
    if not snapshot.get("available"):
        return True
    if snapshot.get("data_complete") is False:
        return True
    budget_percent = (snapshot.get("budget") or {}).get("percent_used")
    if budget_percent is not None and float(budget_percent) >= alert_percent:
        return True
    return any(
        notification.get("state") == "ALARM"
        for notification in snapshot.get("notifications") or []
    )


def build_report(
    bedrock: dict[str, Any],
    anthropic: dict[str, Any],
    *,
    generated_at: str,
    period_start: str,
    period_end: str,
    alert_percent: float = 100.0,
) -> dict[str, Any]:
    warnings = [
        warning
        for snapshot in (bedrock, anthropic)
        for warning in snapshot.get("warnings") or []
    ]
    both_available = (
        bedrock.get("available")
        and anthropic.get("available")
        and anthropic.get("data_complete") is not False
    )
    combined = None
    if both_available:
        bedrock_cost = bedrock.get("mtd_cost_usd")
        anthropic_cost = anthropic.get("mtd_cost_usd")
        if bedrock_cost is not None and anthropic_cost is not None:
            combined = float(_decimal(bedrock_cost) + _decimal(anthropic_cost))
    status = (
        "alert"
        if _provider_alert(bedrock, alert_percent)
        or _provider_alert(anthropic, alert_percent)
        else "healthy"
    )
    return {
        "status": status,
        "generated_at": generated_at,
        "period": {"starting_at": period_start, "ending_at": period_end},
        "combined_mtd_cost_usd": combined,
        "providers": {"aws_bedrock": bedrock, "anthropic": anthropic},
        "warnings": warnings,
    }


def _money(value: Any) -> str:
    return "unavailable" if value is None else f"${float(value):,.2f}"


def _tokens(value: Any) -> str:
    return "unavailable" if value is None else f"{int(value):,}"


def _escape(value: Any) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_slack_blocks(report: dict[str, Any]) -> list[dict[str, Any]]:
    status = report["status"]
    bedrock = report["providers"]["aws_bedrock"]
    anthropic = report["providers"]["anthropic"]
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"AI Usage Alert - {status.title()}",
                "emoji": False,
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"MTD UTC `{_escape(report['period']['starting_at'])}` to "
                        f"`{_escape(report['period']['ending_at'])}` · generated "
                        f"`{_escape(report['generated_at'])}`"
                    ),
                }
            ],
        },
    ]
    if report.get("combined_mtd_cost_usd") is not None:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Combined MTD cost*\n{_money(report['combined_mtd_cost_usd'])}",
                },
            }
        )
    blocks.append({"type": "divider"})

    if bedrock.get("available"):
        budget = bedrock.get("budget") or {}
        iam = bedrock.get("iam") or {}
        alarm_count = sum(
            1
            for notification in bedrock.get("notifications") or []
            if notification.get("state") == "ALARM"
        )
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "*AWS Bedrock*"},
                "fields": [
                    {
                        "type": "mrkdwn",
                        "text": f"*MTD cost*\n{_money(bedrock.get('mtd_cost_usd'))}",
                    },
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"*Budget*\n{_money(budget.get('limit_usd'))} · "
                            f"{budget.get('percent_used', 'unavailable')}%"
                        ),
                    },
                    {
                        "type": "mrkdwn",
                        "text": f"*IAM users*\n{_tokens(iam.get('users'))}",
                    },
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"*Active credentials*\n{_tokens(iam.get('credentials_active'))} / "
                            f"{_tokens(iam.get('credentials_total'))}"
                        ),
                    },
                    {"type": "mrkdwn", "text": f"*Budget alarms*\n{alarm_count}"},
                    {
                        "type": "mrkdwn",
                        "text": f"*Region*\n`{_escape(bedrock.get('region', '-'))}`",
                    },
                ],
            }
        )
    else:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*AWS Bedrock*\nUnavailable: {_escape(bedrock.get('error', 'unknown error'))}",
                },
            }
        )

    if anthropic.get("available"):
        budget = anthropic.get("budget") or {}
        top_workspaces = anthropic.get("top_workspaces") or []
        workspace_lines = [
            (
                f"• *{_escape(item.get('workspace_name'))}* · "
                f"{_money(item.get('cost_usd'))} · "
                f"{_tokens(item.get('available_days'))} complete day(s)"
            )
            for item in top_workspaces[:3]
        ]
        blocks.extend(
            [
                {"type": "divider"},
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "*Anthropic Workspace Cost*"},
                    "fields": [
                        {
                            "type": "mrkdwn",
                            "text": f"*MTD cost*\n{_money(anthropic.get('mtd_cost_usd'))}",
                        },
                        {
                            "type": "mrkdwn",
                            "text": (
                                "*Budget*\nnot configured"
                                if budget.get("limit_usd") is None
                                else f"*Budget*\n{_money(budget.get('limit_usd'))} · {budget.get('percent_used')}%"
                            ),
                        },
                        {
                            "type": "mrkdwn",
                            "text": (
                                "*Data complete*\n"
                                + ("yes" if anthropic.get("data_complete") else "no")
                            ),
                        },
                        {
                            "type": "mrkdwn",
                            "text": (
                                "*Complete through*\n"
                                f"`{_escape(anthropic.get('data_complete_through') or 'unavailable')}`"
                            ),
                        },
                        {
                            "type": "mrkdwn",
                            "text": f"*Workspaces*\n{_tokens(anthropic.get('workspace_count'))}",
                        },
                    ],
                },
            ]
        )
        if workspace_lines:
            blocks.append(
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": "*Top workspaces*\n" + "\n".join(workspace_lines),
                    },
                }
            )
    else:
        blocks.extend(
            [
                {"type": "divider"},
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": (
                            "*Anthropic Workspace Cost*\nUnavailable: "
                            f"{_escape(anthropic.get('error', 'unknown error'))}"
                        ),
                    },
                },
            ]
        )

    if report.get("warnings"):
        warning_lines = [f"• {_escape(item)}" for item in report["warnings"][:8]]
        blocks.extend(
            [
                {"type": "divider"},
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": "*Warnings*\n" + "\n".join(warning_lines),
                    },
                },
            ]
        )
    return blocks


def build_slack_text(report: dict[str, Any]) -> str:
    parts = [f"AI Usage Alert: {report['status']}"]
    combined = report.get("combined_mtd_cost_usd")
    if combined is not None:
        parts.append(f"combined MTD {_money(combined)}")
    for provider in ("aws_bedrock", "anthropic"):
        snapshot = report["providers"][provider]
        label = snapshot.get("label") or (
            "AWS Bedrock" if provider == "aws_bedrock" else "Anthropic Workspace Cost"
        )
        if snapshot.get("available"):
            parts.append(f"{label} {_money(snapshot.get('mtd_cost_usd'))}")
        else:
            parts.append(f"{label} unavailable")
    return " · ".join(parts)


def _resolve_slack_channel(token: str, channel: str, getter: HttpGetJson) -> str:
    normalized = channel.lstrip("#")
    if normalized.startswith(("C", "G", "D")) and len(normalized) > 1:
        return normalized
    cursor = ""
    for _ in range(100):
        params = {
            "types": "public_channel,private_channel",
            "exclude_archived": "true",
            "limit": 200,
        }
        if cursor:
            params["cursor"] = cursor
        url = f"{SLACK_API_BASE}/conversations.list?{urllib.parse.urlencode(params)}"
        payload = getter(url, {"Authorization": f"Bearer {token}"})
        if not payload.get("ok"):
            raise RuntimeError(
                f"Slack conversations.list failed: {payload.get('error', 'unknown')}"
            )
        for item in payload.get("channels") or []:
            if item.get("name") == normalized:
                return str(item["id"])
        cursor = str((payload.get("response_metadata") or {}).get("next_cursor") or "")
        if not cursor:
            break
    raise RuntimeError(f"Slack channel not found or bot lacks access: {normalized}")


def send_slack_message(
    *,
    token: str,
    channel: str,
    text: str,
    blocks: list[dict[str, Any]],
    http_get_json: HttpGetJson = http_get_json,
    http_post_json: HttpPostJson = http_post_json,
) -> dict[str, Any]:
    if not token.startswith("xoxb-"):
        raise ValueError("Slack bot token must start with xoxb-")
    if not channel.strip():
        raise ValueError("Slack channel is required")
    channel_id = _resolve_slack_channel(token, channel, http_get_json)
    response = http_post_json(
        f"{SLACK_API_BASE}/chat.postMessage",
        {"Authorization": f"Bearer {token}"},
        {"channel": channel_id, "text": text, "blocks": blocks},
    )
    if not response.get("ok"):
        raise RuntimeError(
            f"Slack chat.postMessage failed: {response.get('error', 'unknown')}"
        )
    return response


def _period(now: dt.datetime) -> tuple[str, str]:
    now = now.astimezone(dt.timezone.utc)
    end = now.date() - dt.timedelta(days=1)
    start = end.replace(day=1)
    return start.isoformat(), end.isoformat()


def _optional_float(name: str) -> float | None:
    value = os.environ.get(name, "").strip()
    return float(value) if value else None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect AWS Bedrock and Anthropic workspace MTD cost and optionally send Slack Alert."
    )
    parser.add_argument("--config", help="Path to the shared env config file")
    parser.add_argument(
        "--slack-mode",
        choices=["never", "always", "on-alert"],
        default=os.environ.get("AI_USAGE_SLACK_MODE", "never"),
    )
    parser.add_argument("--channel", default=os.environ.get("SLACK_CHANNEL", ""))
    parser.add_argument("--output", choices=["text", "json"], default="text")
    parser.add_argument(
        "--alert-percent",
        type=float,
        default=float(os.environ.get("AI_USAGE_ALERT_PERCENT", "100")),
    )
    parser.add_argument("--period-start")
    parser.add_argument("--period-end")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--config")
    pre_args, _ = pre_parser.parse_known_args(argv)
    load_config(pre_args.config)
    args = parse_args(argv)

    now = dt.datetime.now(dt.timezone.utc)
    default_start, default_end = _period(now)
    period_start = args.period_start or default_start
    period_end = args.period_end or default_end
    generated_at = now.isoformat(timespec="seconds").replace("+00:00", "Z")

    try:
        account_id = os.environ["BEDROCK_USAGE_AWS_ACCOUNT_ID"]
        budget_name = os.environ["BEDROCK_USAGE_BUDGET_NAME"]
        customer_path = os.environ["BEDROCK_USAGE_CUSTOMER_PATH"]
        region = os.environ.get("BEDROCK_USAGE_AWS_REGION", "us-east-1")
        credential_path = os.environ.get(
            "BEDROCK_USAGE_OPERATOR_CREDENTIALS", ""
        ).strip()
        bedrock = collect_bedrock(
            account_id=account_id,
            budget_name=budget_name,
            customer_path=customer_path,
            region=region,
            aws_env=build_aws_env(credential_path or None),
        )
    except Exception as exc:
        bedrock = unavailable_snapshot("aws_bedrock", str(exc))

    try:
        anthropic = collect_anthropic(
            customer_token=os.environ.get("ERAGON_CUSTOMER_TOKEN", "").strip(),
            period_start=period_start,
            period_end=period_end,
            monthly_budget_usd=_optional_float("ANTHROPIC_MONTHLY_BUDGET_USD"),
            api_base=os.environ.get("ERAGON_KEYS_API_BASE", ERAGON_KEYS_API_BASE),
        )
    except Exception as exc:
        anthropic = unavailable_snapshot("anthropic", str(exc))

    report = build_report(
        bedrock,
        anthropic,
        generated_at=generated_at,
        period_start=period_start,
        period_end=period_end,
        alert_percent=args.alert_percent,
    )
    blocks = build_slack_blocks(report)
    should_send = args.slack_mode == "always" or (
        args.slack_mode == "on-alert" and report["status"] == "alert"
    )
    if should_send:
        send_slack_message(
            token=os.environ.get("SLACK_BOT_TOKEN", "").strip(),
            channel=args.channel,
            text=build_slack_text(report),
            blocks=blocks,
        )

    if args.output == "json":
        print(json.dumps({**report, "slack_blocks": blocks}, indent=2, sort_keys=True))
    else:
        print(build_slack_text(report))
        for warning in report["warnings"]:
            print(f"warning: {warning}")
    return 0 if bedrock.get("available") and anthropic.get("available") else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
