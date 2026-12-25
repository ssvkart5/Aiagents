import os
import json
import re
import hashlib
import hmac
import base64
import logging
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)

AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
ALERTS_TABLE = os.getenv("ALERTS_TABLE", "sre-alerts")
INCIDENTS_TABLE = os.getenv("INCIDENTS_TABLE", "sre-incidents")
WEBHOOK_TOKEN = os.getenv("WEBHOOK_TOKEN", "")
BEDROCK_MODEL_ID = os.getenv("BEDROCK_MODEL_ID", "")
CORRELATION_WINDOW_MINUTES = int(os.getenv("CORRELATION_WINDOW_MINUTES", "15"))
AI_CONFIDENCE_THRESHOLD = float(os.getenv("AI_CONFIDENCE_THRESHOLD", "0.92"))
ENABLE_AI = os.getenv("ENABLE_AI", "false").lower() == "true"

dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
alerts_table = dynamodb.Table(ALERTS_TABLE)
incidents_table = dynamodb.Table(INCIDENTS_TABLE)
bedrock = boto3.client("bedrock-runtime", region_name=AWS_REGION)


def response(status: int, body: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body, default=str),
    }


def parse_event(event: dict) -> dict:
    body = event.get("body")
    if body is None:
        return event
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    return json.loads(body) if isinstance(body, str) else body


def authorize(event: dict) -> bool:
    if not WEBHOOK_TOKEN:
        LOG.error("WEBHOOK_TOKEN is not configured; rejecting request")
        return False
    headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
    supplied = headers.get("x-webhook-token", "")
    return hmac.compare_digest(supplied, WEBHOOK_TOKEN)


def tags_to_dict(tags: Any) -> dict:
    result = {}
    if isinstance(tags, dict):
        return {str(k).lower(): str(v) for k, v in tags.items()}
    if isinstance(tags, str):
        tags = [part.strip() for part in tags.split(",")]
    if isinstance(tags, list):
        for item in tags:
            if isinstance(item, str) and ":" in item:
                k, v = item.split(":", 1)
                result[k.strip().lower()] = v.strip()
    return result


def first(*values):
    for value in values:
        if value is not None and str(value).strip():
            return value
    return ""


def normalize_alert(raw: dict) -> dict:
    tags = tags_to_dict(raw.get("tags"))
    title = str(first(raw.get("title"), raw.get("alert_title"), raw.get("name"), "Datadog alert"))
    text = str(first(raw.get("text"), raw.get("message"), raw.get("alert_message"), title))
    host = str(first(raw.get("hostname"), raw.get("host"), tags.get("host"), raw.get("resource_id"), "unknown"))
    service = str(first(raw.get("service"), tags.get("service"), tags.get("service_name"), "unknown"))
    env = str(first(raw.get("env"), tags.get("env"), tags.get("environment"), "unknown"))
    metric = str(first(raw.get("metric"), raw.get("metric_name"), tags.get("metric"), ""))
    alert_type = str(first(raw.get("alert_type"), raw.get("type"), "monitor"))
    alert_id = str(first(raw.get("alert_id"), raw.get("id"), raw.get("event_id"), ""))
    status = str(first(raw.get("alert_status"), raw.get("status"), "unknown")).lower()

    # Conservative fallback: retain title tokens as the metric identity if no metric field exists.
    metric_identity = metric.lower().strip() or re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    canonical = {
        "service": service.lower().strip(),
        "environment": env.lower().strip(),
        "resource": host.lower().strip(),
        "metric": metric_identity,
        "alert_type": alert_type.lower().strip(),
    }
    fingerprint_source = "|".join(canonical.values())
    fingerprint = hashlib.sha256(fingerprint_source.encode()).hexdigest()

    received_at = datetime.now(timezone.utc).isoformat()
    return {
        "alert_id": alert_id or hashlib.sha256(
            f"{fingerprint}|{title}|{text}|{received_at}".encode()
        ).hexdigest()[:24],
        "title": title[:500],
        "text": text[:3000],
        "service": service,
        "environment": env,
        "resource": host,
        "metric": metric_identity,
        "alert_type": alert_type,
        "status": status,
        "fingerprint": fingerprint,
        "service_env": f"{service.lower()}#{env.lower()}",
        "received_at": received_at,
        "tags": tags,
    }


def recent_incidents(service_env: str, since_iso: str) -> list:
    result = incidents_table.query(
        IndexName="service-env-created-at-index",
        KeyConditionExpression=Key("service_env").eq(service_env) & Key("created_at").gte(since_iso),
        ScanIndexForward=False,
        Limit=50,
    )
    return result.get("Items", [])


def ai_match(incoming: dict, candidate: dict) -> dict:
    if not ENABLE_AI or not BEDROCK_MODEL_ID:
        return {"same_issue": False, "confidence": 0.0, "reason": "AI matching disabled"}

    # Hard safety gates: do not ask the model to correlate across service, environment, or resource.
    for field in ("service", "environment", "resource"):
        if str(incoming.get(field, "")).lower() != str(candidate.get(field, "")).lower():
            return {"same_issue": False, "confidence": 0.0, "reason": f"{field} mismatch"}

    prompt = f"""You are a conservative SRE alert deduplication classifier.
Decide whether two monitoring alerts are duplicate notifications of the SAME underlying alert condition.
Do not merge merely related symptoms. High CPU and high memory are different conditions.
Return ONLY JSON with keys: same_issue (boolean), confidence (number 0..1), reason (short string).
Alert A: {json.dumps({'title': incoming['title'], 'text': incoming['text'], 'metric': incoming['metric'], 'alert_type': incoming['alert_type']})}
Alert B: {json.dumps({'title': candidate.get('title',''), 'text': candidate.get('summary',''), 'metric': candidate.get('metric',''), 'alert_type': candidate.get('alert_type','')})}
"""
    try:
        payload = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 250,
            "temperature": 0,
            "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
        }
        result = bedrock.invoke_model(
            modelId=BEDROCK_MODEL_ID,
            body=json.dumps(payload),
            contentType="application/json",
            accept="application/json",
        )
        data = json.loads(result["body"].read())
        content = data.get("content", [{}])[0].get("text", "{}")
        match = re.search(r"\{.*\}", content, re.DOTALL)
        parsed = json.loads(match.group(0)) if match else {}
        return {
            "same_issue": parsed.get("same_issue") is True,
            "confidence": float(parsed.get("confidence", 0)),
            "reason": str(parsed.get("reason", "No explanation"))[:500],
        }
    except Exception:
        LOG.exception("Bedrock semantic matching failed; falling back to separate incident")
        return {"same_issue": False, "confidence": 0.0, "reason": "AI analysis unavailable"}


def put_alert_once(alert: dict) -> bool:
    try:
        alerts_table.put_item(
            Item={
                "alert_id": alert["alert_id"],
                "fingerprint": alert["fingerprint"],
                "received_at": alert["received_at"],
                "title": alert["title"],
                "service_env": alert["service_env"],
            },
            ConditionExpression="attribute_not_exists(alert_id)",
        )
        return True
    except dynamodb.meta.client.exceptions.ConditionalCheckFailedException:
        return False


def create_incident(alert: dict) -> str:
    incident_id = "inc-" + hashlib.sha256(
        f"{alert['fingerprint']}|{alert['received_at']}".encode()
    ).hexdigest()[:16]
    incidents_table.put_item(Item={
        "incident_id": incident_id,
        "service_env": alert["service_env"],
        "created_at": alert["received_at"],
        "updated_at": alert["received_at"],
        "fingerprint": alert["fingerprint"],
        "service": alert["service"],
        "environment": alert["environment"],
        "resource": alert["resource"],
        "metric": alert["metric"],
        "alert_type": alert["alert_type"],
        "title": alert["title"],
        "summary": alert["text"],
        "alert_count": 1,
        "alert_ids": [alert["alert_id"]],
        "correlation_method": "new_incident",
        "confidence": Decimal("1.0"),
        "status": "open",
        "human_review_required": True,
    })
    return incident_id


def append_to_incident(incident: dict, alert: dict, method: str, confidence: float, reason: str = ""):
    incidents_table.update_item(
        Key={"incident_id": incident["incident_id"]},
        UpdateExpression=(
            "SET updated_at = :updated, alert_count = if_not_exists(alert_count, :zero) + :one, "
            "alert_ids = list_append(if_not_exists(alert_ids, :empty), :ids), "
            "last_alert_title = :title, last_correlation_method = :method, "
            "last_confidence = :confidence, last_reason = :reason"
        ),
        ExpressionAttributeValues={
            ":updated": alert["received_at"],
            ":zero": 0,
            ":one": 1,
            ":empty": [],
            ":ids": [alert["alert_id"]],
            ":title": alert["title"],
            ":method": method,
            ":confidence": Decimal(str(round(confidence, 4))),
            ":reason": reason[:500],
        },
    )


def process_alert(raw: dict) -> dict:
    alert = normalize_alert(raw)

    # Recovery notifications are acknowledged but do not create a new incident.
    # Incident closure is intentionally left for a later lifecycle enhancement.
    if alert["status"] in {"recovered", "resolve", "resolved", "ok", "recovery"}:
        return {
            "result": "recovery_received",
            "alert_id": alert["alert_id"],
            "message": "Recovery notification received; incident closure is not enabled in this POC.",
        }

    if not put_alert_once(alert):
        return {
            "result": "duplicate_delivery",
            "alert_id": alert["alert_id"],
            "message": "This Datadog alert ID has already been processed.",
        }

    now = datetime.now(timezone.utc)
    since = (now - timedelta(minutes=CORRELATION_WINDOW_MINUTES)).isoformat()
    candidates = recent_incidents(alert["service_env"], since)

    # First pass: exact deterministic fingerprint.
    for candidate in candidates:
        if candidate.get("fingerprint") == alert["fingerprint"]:
            append_to_incident(candidate, alert, "exact_fingerprint", 1.0)
            return {
                "result": "duplicate_grouped",
                "incident_id": candidate["incident_id"],
                "method": "exact_fingerprint",
                "confidence": 1.0,
                "alert_id": alert["alert_id"],
            }

    # Second pass: AI semantic comparison against recent candidates.
    if ENABLE_AI:
        for candidate in candidates:
            match = ai_match(alert, candidate)
            if match["same_issue"] and match["confidence"] >= AI_CONFIDENCE_THRESHOLD:
                append_to_incident(
                    candidate, alert, "bedrock_semantic", match["confidence"], match["reason"]
                )
                return {
                    "result": "duplicate_grouped",
                    "incident_id": candidate["incident_id"],
                    "method": "bedrock_semantic",
                    "confidence": match["confidence"],
                    "reason": match["reason"],
                    "alert_id": alert["alert_id"],
                }

    incident_id = create_incident(alert)
    return {
        "result": "new_incident",
        "incident_id": incident_id,
        "method": "new_incident",
        "confidence": 1.0,
        "alert_id": alert["alert_id"],
    }


def lambda_handler(event, context):
    try:
        if not authorize(event):
            return response(401, {"error": "Unauthorized"})
        raw = parse_event(event)
        if not isinstance(raw, dict):
            return response(400, {"error": "Expected a JSON object"})
        result = process_alert(raw)
        return response(200, result)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return response(400, {"error": "Invalid JSON payload"})
    except Exception:
        LOG.exception("Alert processing failed")
        return response(500, {"error": "Alert processing failed"})
