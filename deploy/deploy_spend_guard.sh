#!/usr/bin/env bash
# Create or update one spend guard stack and upload the guard code to it.
#
#   deploy/deploy_spend_guard.sh \
#     --config guard.toml --region us-east-1 \
#     --log-group-arns "arn:aws:logs:us-east-1:123456789012:log-group:/aws/bedrock/invocations:*" \
#     [--schedule "rate(5 minutes)"] [--alarm-topic-arn ARN] [--non-prod] [--plan]
#
# --plan shows what would change and changes nothing.
# Uses the caller's AWS credentials (AWS_PROFILE and so on).
set -euo pipefail

REPO_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
TEMPLATE="$REPO_ROOT/deploy/spend-guard.yml"
GUARD_PY="$REPO_ROOT/bedrock-customer-usage/scripts/bedrock_spend_guard.py"

CONFIG="" REGION="" LOG_GROUP_ARNS="" SCHEDULE="rate(5 minutes)" TOPIC="" NON_PROD=0 PLAN=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) CONFIG="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
    --log-group-arns) LOG_GROUP_ARNS="$2"; shift 2 ;;
    --schedule) SCHEDULE="$2"; shift 2 ;;
    --alarm-topic-arn) TOPIC="$2"; shift 2 ;;
    --non-prod) NON_PROD=1; shift ;;
    --plan) PLAN=1; shift ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ -f "$CONFIG" && -n "$REGION" && -n "$LOG_GROUP_ARNS" ]] || {
  echo "--config, --region and --log-group-arns are required" >&2; exit 2; }

# Validate the config with the guard's own parser, and read the names from it.
read -r NAME CUSTOMER_PATH NAMESPACE STATE_BACKEND STATE_PARAM MODE LIMITS_PARAM < <(
  python3 -I - "$GUARD_PY" "$CONFIG" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("guard", sys.argv[1])
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)
cfg = guard.parse_config(open(sys.argv[2], encoding="utf-8").read())
print(cfg["name"], cfg["customer_path"],
      (cfg["heartbeat"] or {}).get("namespace", "-"),
      cfg["state"]["backend"], cfg["state"].get("parameter", "-"), cfg["mode"],
      (cfg["limits_store"] or {}).get("parameter", "-"))
PY
)
[[ "$STATE_BACKEND" == "ssm" && "$STATE_PARAM" == "/bedrock-spend-guard/$NAME/state" ]] || {
  echo "config needs [state] backend = \"ssm\", parameter = \"/bedrock-spend-guard/$NAME/state\"" >&2
  exit 2; }
[[ "$NAMESPACE" != "-" ]] || { echo "config needs a [heartbeat] section" >&2; exit 2; }
[[ "$LIMITS_PARAM" == "/bedrock-spend-guard/$NAME/limits" ]] || {
  echo "config needs [limits] backend = \"ssm\", parameter = \"/bedrock-spend-guard/$NAME/limits\"" >&2
  exit 2; }

STACK="bedrock-spend-guard-$NAME"
TAGS=("Project=bedrock-spend-guard" "Guard=$NAME")
[[ "$NON_PROD" == 1 ]] && TAGS+=("VantaNonProd=true")

echo "stack=$STACK region=$REGION path=$CUSTOMER_PATH mode=$MODE schedule=$SCHEDULE non_prod=$NON_PROD"

DEPLOY_ARGS=(
  cloudformation deploy
  --region "$REGION"
  --stack-name "$STACK"
  --template-file "$TEMPLATE"
  --capabilities CAPABILITY_NAMED_IAM
  --no-fail-on-empty-changeset
  --tags "${TAGS[@]}"
  --parameter-overrides
  "GuardName=$NAME"
  "CustomerPath=$CUSTOMER_PATH"
  "ConfigToml=$(cat "$CONFIG")"
  "LogGroupArns=$LOG_GROUP_ARNS"
  "ScheduleExpression=$SCHEDULE"
  "HeartbeatNamespace=$NAMESPACE"
  "AlarmTopicArn=$TOPIC"
  "LogRetentionDays=365"
)

if [[ "$PLAN" == 1 ]]; then
  AWS_PAGER="" aws "${DEPLOY_ARGS[@]}" --no-execute-changeset
  echo "plan only: nothing was changed. Review the change set above, then delete it."
  exit 0
fi

AWS_PAGER="" aws "${DEPLOY_ARGS[@]}"

WORK=$(mktemp -d)
trap '/bin/rm -f "$WORK/index.py" "$WORK/guard.zip"; rmdir "$WORK"' EXIT
cp "$GUARD_PY" "$WORK/index.py"
(cd "$WORK" && zip -q guard.zip index.py)
AWS_PAGER="" aws lambda update-function-code \
  --region "$REGION" \
  --function-name "$STACK" \
  --zip-file "fileb://$WORK/guard.zip" \
  --query '[FunctionName,CodeSha256,LastUpdateStatus]' --output text
AWS_PAGER="" aws lambda wait function-updated --region "$REGION" --function-name "$STACK"
echo "deployed: $STACK"
