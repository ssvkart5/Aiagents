import os
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")

from src.app import normalize_alert


def test_same_alert_has_same_fingerprint():
    a = {
        "alert_id": "a-1", "title": "CPU high",
        "service": "payments", "env": "prod",
        "hostname": "i-123", "metric": "system.cpu.user",
        "alert_type": "metric"
    }
    b = dict(a, alert_id="a-2")
    assert normalize_alert(a)["fingerprint"] == normalize_alert(b)["fingerprint"]


def test_different_metric_has_different_fingerprint():
    base = {
        "title": "Threshold exceeded", "service": "payments",
        "env": "prod", "hostname": "i-123", "alert_type": "metric"
    }
    cpu = normalize_alert(dict(base, metric="system.cpu.user"))
    mem = normalize_alert(dict(base, metric="system.mem.used"))
    assert cpu["fingerprint"] != mem["fingerprint"]
