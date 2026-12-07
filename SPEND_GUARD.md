# Spend guard: stop a customer's direct Bedrock keys at a spend cap

Direct Bedrock credentials have no spend limit of their own, and AWS billing
data (Budgets, Cost Explorer) arrives hours to days late. The spend guard is a
scheduled Lambda that measures a customer's spend from Bedrock invocation logs
and switches their credentials off when it reaches the stop line.

It is not on the request path. It limits overshoot to a few minutes of spend;
it does not make the cap exact.

## What one run does

1. Lists the IAM users under the customer path (one folder under
   `/bedrock-customers/`; the guard refuses any other path).
2. Sums their tokens since `window_start` from the invocation log groups, with
   CloudWatch Logs Insights. Older buckets are added to a saved total once;
   the last `settle_lag_minutes` are read again every run.
3. Prices the tokens with the config's price table.
4. Stops the customer when spend is at or above `stop_at_usd`, or when spend
   could not be measured for `fail_closed_minutes`.
5. Sends a heartbeat metric. Alarms fire when the guard stops running, cannot
   measure, has stopped the customer, or fails.

Stopping means: every Active access key and Bedrock bearer key of every user
under the path is set to Inactive, and the stack's deny policy
(`BedrockSpendGuardStop-<name>`, denies `bedrock:*`) is attached to each user.
Nothing is deleted. The guard never re-enables anything, and while spend stays
above the stop line it stops a re-enabled key again on its next run.

## What it does not cover

- **Spend between runs.** Measured on 2026-12-06 in us-east-1 with a
  one-minute schedule: a log record became readable 2.3 to 3.3 minutes after
  its call, and the key was refused about 1.6 minutes after the run that
  followed the crossing. Expect the stop about 3 to 5 minutes after the line
  is crossed with `rate(1 minute)`, longer with a slower schedule. Set
  `stop_at_usd` below `cap_usd` by what the customer can spend in that time.
  One test, one region: measure again at launch.
- **A region with no log group in the config.** Calls there are not counted.
  Every region the customer can call needs invocation logging to CloudWatch
  Logs and an entry under `guard.log_groups`. Limit the customer's IAM policy
  to those regions.
- **A guard that is not running.** The `not-running` alarm is the only signal.
  Give the alarms an SNS topic someone reads.
- **Cache-read tokens are an estimate.** The log's own cache-read count is
  missing on many records, so the guard falls back to the usage in the
  response body. Against billed usage for one day (2026-09-05,
  ap-southeast-1): input, output and cache-write tokens were within 0.2%;
  cache-read was within 0.2% for one model, 10% high for another and 8% low
  for a third (a small one). Without the fallback it was up to 70% low.
- **A model AWS does not list** is charged at the highest rate priced in
  that run, and the `bad-limits-or-price` alarm fires.

## Launch

Prerequisites: AWS CLI v2, Python 3.11+, credentials that may create IAM roles
and policies. Creating the stack and creating customer keys are changes in the
production account: say what they do and get approval first.

1. Copy `bedrock-customer-usage/spend-guard.example.toml`, fill it in, and set:

   ```toml
   [guard]
   stop_policy_arn = "arn:aws:iam::<account>:policy/BedrockSpendGuardStop-<name>"
   mode = "dry-run"          # first deploy
   [state]
   backend = "ssm"
   parameter = "/bedrock-spend-guard/<name>/state"
   region = "<stack region>"
   [heartbeat]
   namespace = "BedrockSpendGuard"
   region = "<stack region>"
   ```

   The whole file must stay under about 3,500 characters (it is stored in a
   Lambda environment variable). It holds no secrets.

2. Deploy in dry-run and read one report:

   ```bash
   deploy/deploy_spend_guard.sh --config guard.toml --region us-east-1 \
     --log-group-arns "arn:aws:logs:us-east-1:<account>:log-group:/aws/bedrock/invocations:*" \
     --schedule "rate(1 minute)" --alarm-topic-arn <sns topic arn>
   aws lambda invoke --region us-east-1 \
     --function-name bedrock-spend-guard-<name> /dev/stdout
   ```

   `--plan` shows the change set and changes nothing. `--non-prod` adds the
   `VantaNonProd=true` tag; use it only for a test stack.

3. Change `mode` to `"enforce"` and deploy again. Do this before the customer
   gets a key.

4. Create the customer's keys under the same path
   (`scripts/create_bedrock_customer_key.sh`, with
   `BEDROCK_KEY_CUSTOMER_PATH` set to the guard's `customer_path`).

## Change limits at run time (no deploy)

The guard reads `/bedrock-spend-guard/<name>/limits` (SSM) on every run, so a
change applies within a minute:

```bash
G="python3 bedrock-customer-usage/scripts/bedrock_spend_guard.py --config guard.toml"
$G --show-limits
$G --set-limits '{"cap_usd": 250000}'            # stop line keeps its margin
$G --set-limits '{"refresh": "monthly"}'         # or a number of days, or null
$G --set-limits '{"window_end": "2027-03-07T00:00:00Z"}'
$G --set-limits '{"alert_at_fraction": 0.9, "alert_usd_per_hour": 15000}'
```

Keys: `cap_usd`, `stop_at_usd`, `window_start`, `window_end`, `refresh`,
`alert_at_fraction`, `alert_usd_per_hour`. An invalid change is refused and
nothing is written. If the parameter is edited by hand into something invalid,
the guard keeps the last good limits and the `bad-limits-or-price` alarm
fires. To go back to the deployed values, write `{}` to the parameter.

With `refresh`, the quota starts again every period from `window_start`
(monthly keeps the day and time, UTC). With `auto_resume = true` the guard
re-opens what it closed itself (detaches its deny policy, switches its own
switched-off keys back on) once spend is under the stop line and inside the
window again: after a refresh, or after the cap is raised.

## Prices

Each call is priced by its model, region and routing (global, or regional at
the regional rate) from the AWS Price List, including long-context prices
(prompt above `long_context_tokens`, 200,000 unless set) and 5-minute vs
1-hour cache writes (the response body says which for some calls; the rest is
charged at the 1-hour rate). A `[prices."<model>"]` entry replaces the Price
List rate for that model, for a negotiated price. List price can be above what
AWS bills under a discount, so the guard may stop early, never late.

## Alerts

`quota-used` (share of the period's quota at or above `alert_at_fraction`),
`spend-per-hour` (last hour at or above `alert_usd_per_hour`),
`stopped-customer`, `not-running`, `cannot-measure`, `errors`, and
`bad-limits-or-price`. All go to the `--alarm-topic-arn` topic.

## After a stop

To let the customer continue, in this order:

1. Raise `cap_usd` and `stop_at_usd` (or move `window_start`) and deploy.
   Otherwise the next run stops them again.
2. Detach `BedrockSpendGuardStop-<name>` from each user.
3. Set the credentials back to Active.

## Remove a guard

The stack cannot be deleted while its deny policy is attached to a user, and a
running guard re-attaches it. So:

1. `aws events disable-rule --name bedrock-spend-guard-<name>`
2. Detach the deny policy from every user under the path.
3. `aws cloudformation delete-stack --stack-name bedrock-spend-guard-<name>`

Removing the guard leaves the customer's keys as they are, with no limit.
Disable or delete the keys first if they should not keep working.

## Cost

Each run is one Logs Insights query per log group over about
`settle_lag_minutes` of logs, billed by bytes scanned. At the heaviest traffic
seen in this account (about 3.2 GB of logs an hour in one region), a
one-minute schedule scans roughly 0.5 to 0.8 GB a run. Lambda, the SSM
parameter and the four alarms are small next to that.

## Local dry run

```bash
bedrock-customer-usage/scripts/bedrock_spend_guard.py --config guard.toml
```

Uses the AWS CLI credentials in the environment and a file for state
(`[state] backend = "file"`). It never stops anything unless the config says
`mode = "enforce"` and the command has `--enforce`.

## Tests

```bash
python3 -m unittest discover -s tests
```
