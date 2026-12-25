# SRE Alert Deduplication Agent POC

Datadog webhook -> API Gateway -> Lambda -> DynamoDB, with optional Claude semantic matching through Amazon Bedrock.

## What this POC does

- Authenticates Datadog webhook requests with `x-webhook-token`.
- Normalizes incoming alert payloads.
- Creates deterministic fingerprints from service, environment, resource, metric and alert type.
- Prevents duplicate processing of the same `alert_id`.
- Groups exact fingerprint matches within a configurable time window.
- Optionally asks Claude on Amazon Bedrock to compare differently worded alerts.
- Requires a high AI confidence threshold (default 0.92).
- Never suppresses Datadog alerts or performs remediation.

## Prerequisites

- AWS account and credentials configured (`aws sts get-caller-identity`).
- Terraform >= 1.5.
- Python 3.12 for Lambda runtime; Python 3.10+ for local tests.
- Datadog account with permission to configure a webhook integration.
- For AI mode: Bedrock model access enabled in the selected AWS region.

## Deploy

From `infrastructure/`:

```bash
export TF_VAR_webhook_token="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
terraform init
terraform plan
terraform apply
terraform output -raw webhook_url
```

Keep the token value securely. Terraform variables can be recorded in state; for production, replace the environment variable with a Secrets Manager lookup and restrict state access.

Initial deployment uses rule-based matching only:

```bash
terraform apply \
  -var='enable_ai=false'
```

To enable Bedrock semantic matching, choose a Claude model ID enabled in your region. Supply the exact model ID accepted by Bedrock in that region:

```bash
terraform apply \
  -var='enable_ai=true' \
  -var='bedrock_model_id=YOUR_BEDROCK_CLAUDE_MODEL_ID'
```

The Lambda execution role includes `bedrock:InvokeModel`. For production, scope this permission to the exact model ARN.

## Configure Datadog

1. In Datadog, configure a webhook integration.
2. Set the webhook URL to the Terraform `webhook_url` output.
3. Add a custom HTTP header as JSON:
   ```json
   {"x-webhook-token":"YOUR_WEBHOOK_TOKEN"}
   ```
   Datadog supports custom headers and custom JSON payload templates in its Webhooks integration.
4. Set the custom payload to the contents of `datadog-payload.json`. It maps Datadog variables such as `$ID`, `$ALERT_TITLE`, `$HOSTNAME`, `$ALERT_METRIC`, `$TAGS[service]`, and `$TAGS[env]` into the fields expected by this Lambda.
5. In the monitor message, notify `@webhook-YOUR_WEBHOOK_NAME`.
6. Ensure your monitors have `service` and `env` tags. The hostname and metric fields improve correlation quality.

Datadog monitor notification variables differ by integration and monitor type. Map the Datadog template variables into a JSON object using the Datadog webhook integration's supported custom payload format. Do not assume every monitor automatically sends all fields shown above.

## Test the endpoint

```bash
URL="$(cd infrastructure && terraform output -raw webhook_url)"
TOKEN="$TF_VAR_webhook_token"

curl -i -X POST "$URL" \
  -H "content-type: application/json" \
  -H "x-webhook-token: $TOKEN" \
  -d '{
    "alert_id":"dd-1001",
    "title":"CPU utilization above 90%",
    "text":"CPU usage exceeded 90 percent on payment-api host i-abc123",
    "service":"payment-api",
    "env":"prod",
    "hostname":"i-abc123",
    "metric":"system.cpu.user",
    "alert_type":"metric",
    "alert_status":"alert",
    "tags":["team:payments","service:payment-api","env:prod"]
  }'
```

Send another alert with a different `alert_id` but the same service, environment, hostname, metric and alert type. It should be grouped into the same incident.

Send the exact same `alert_id` again. It should return `duplicate_delivery`.

For semantic testing, enable AI and send a different title/text while keeping the service, environment and resource identical. Claude may group it only if it returns `same_issue=true` and confidence >= threshold.

## Run unit tests

From the project root:

```bash
python -m pip install -r requirements.txt
python -m pytest -q
```

## Important POC limitations

- The GSI query uses a 15-minute correlation window and a limit of 50 candidates. This is suitable for a small POC, not high-volume production.
- The alert record is written before incident creation. A transient failure between those operations can leave an alert recorded without an incident; production should use DynamoDB transactions or a durable queue/retry design.
- The sample stores alert IDs in a DynamoDB list. Add bounded retention/archival before high-volume use.
- The sample does not implement incident closure, TTL cleanup, DLQ, rate limiting, WAF, or a dashboard.
- A webhook token in Lambda environment variables and Terraform state is acceptable only for a controlled POC. Use Secrets Manager and protected remote Terraform state for production.
- AI output is treated as advisory. It never causes alert suppression or automated remediation.

## Recommended production evolution

Datadog -> API Gateway -> SQS -> Lambda workers -> DynamoDB.
Add DLQ, idempotent transactions, Secrets Manager, CloudWatch alarms, TTL/retention, audit records, and human-approved incident actions.
