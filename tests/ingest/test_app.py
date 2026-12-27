import pytest
from pydantic import ValidationError

from ingest.config import Settings

from .conftest import AUTH, am_alert, webhook

# --- auth -----------------------------------------------------------------

def test_missing_token_is_401(client, store):
    r = client.post("/alerts", json=webhook(am_alert()))
    assert r.status_code == 401
    assert store.jobs == {}


def test_wrong_token_is_401(client):
    r = client.post("/alerts", json=webhook(am_alert()), headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401


def test_non_bearer_scheme_is_401(client):
    r = client.post("/alerts", json=webhook(am_alert()), headers={"Authorization": "Basic dGVzdA=="})
    assert r.status_code == 401


def test_investigate_needs_auth_too(client):
    r = client.post("/investigate", json={"labels": {"alertname": "X"}})
    assert r.status_code == 401


def test_settings_refuse_to_start_without_token():
    with pytest.raises(ValidationError, match="INGEST_TOKEN"):
        Settings(_env_file=None)


def test_settings_refuse_short_token():
    with pytest.raises(ValidationError, match="16 characters"):
        Settings(_env_file=None, token="short")


def test_auth_can_be_disabled_explicitly(store):
    from fastapi.testclient import TestClient

    from ingest.app import create_app

    c = TestClient(create_app(Settings(_env_file=None, auth_disabled=True), store))
    assert c.post("/alerts", json=webhook(am_alert())).status_code == 202


# --- splitting, dedupe -----------------------------------------------------

def test_grouped_webhook_becomes_one_job_per_alert(client, store):
    body = webhook(am_alert("f1"), am_alert("f2"), am_alert("f3"))
    r = client.post("/alerts", json=body, headers=AUTH)
    assert r.status_code == 202
    assert r.json() == {"received": 3, "enqueued": [1, 2, 3], "duplicates": 0, "filtered": {}}
    assert {j.alert.fingerprint for j in store.jobs.values()} == {"f1", "f2", "f3"}


def test_resend_of_same_alert_is_a_duplicate(client, store):
    body = webhook(am_alert("f1"))
    client.post("/alerts", json=body, headers=AUTH)
    r = client.post("/alerts", json=body, headers=AUTH)
    assert r.json()["enqueued"] == []
    assert r.json()["duplicates"] == 1
    assert len(store.jobs) == 1


def test_new_firing_episode_is_a_new_job(client, store):
    client.post("/alerts", json=webhook(am_alert("f1", starts_at="2026-12-24T10:00:00Z")), headers=AUTH)
    r = client.post("/alerts", json=webhook(am_alert("f1", starts_at="2026-12-24T12:00:00Z")), headers=AUTH)
    assert r.json()["enqueued"] == [2]


def test_same_instant_in_other_timezone_is_still_a_duplicate(client, store):
    client.post("/alerts", json=webhook(am_alert("f1", starts_at="2026-12-24T10:00:00Z")), headers=AUTH)
    r = client.post("/alerts", json=webhook(am_alert("f1", starts_at="2026-12-24T05:00:00-05:00")), headers=AUTH)
    assert r.json()["duplicates"] == 1


def test_job_carries_the_normalized_alert(client, store):
    client.post("/alerts", json=webhook(am_alert("f1", pod="web-1")), headers=AUTH)
    job = store.jobs[1]
    assert job.source == "alertmanager"
    assert job.alert.alertname == "KubePodCrashLooping"
    assert job.alert.labels["pod"] == "web-1"
    assert job.alert.starts_at.isoformat() == "2026-12-24T10:00:00+00:00"


# --- filtering --------------------------------------------------------------

@pytest.mark.parametrize(
    ("alert", "reason"),
    [
        (am_alert(status="resolved"), "resolved"),
        (am_alert(alertname="Watchdog", severity="none"), "ignored_alertname"),
        (am_alert(namespace="incident-agent"), "ignored_namespace"),
        (am_alert(severity="info"), "severity"),
        (am_alert(severity=None), "severity"),
    ],
)
def test_filtered_alerts_are_not_enqueued(client, store, alert, reason):
    r = client.post("/alerts", json=webhook(alert), headers=AUTH)
    assert r.status_code == 202
    assert r.json()["filtered"] == {reason: 1}
    assert store.jobs == {}


def test_mixed_batch_keeps_only_actionable_alerts(client, store):
    body = webhook(am_alert("keep"), am_alert("gone", status="resolved"), am_alert("info", severity="info"))
    r = client.post("/alerts", json=body, headers=AUTH)
    assert r.json()["enqueued"] == [1]
    assert r.json()["filtered"] == {"resolved": 1, "severity": 1}


def test_empty_severity_allowlist_disables_that_filter(make_client, store):
    c = make_client(allowed_severities=[])
    r = c.post("/alerts", json=webhook(am_alert(severity="info")), headers=AUTH)
    assert r.json()["enqueued"] == [1]


def test_csv_env_lists(monkeypatch):
    monkeypatch.setenv("INGEST_TOKEN", "x" * 16)
    monkeypatch.setenv("INGEST_IGNORE_NAMESPACES", "incident-agent, kube-system")
    assert Settings(_env_file=None).ignore_namespaces == ["incident-agent", "kube-system"]


# --- malformed input --------------------------------------------------------

def test_invalid_payload_is_422(client):
    r = client.post("/alerts", json={"version": "4", "alerts": [{"status": "firing"}]}, headers=AUTH)
    assert r.status_code == 422


def test_unknown_webhook_version_is_422(client):
    body = webhook(am_alert())
    body["version"] = "5"
    assert client.post("/alerts", json=body, headers=AUTH).status_code == 422


def test_non_json_is_422(client):
    r = client.post("/alerts", content=b"not json", headers=AUTH)
    assert r.status_code == 422


def test_body_over_limit_is_413(make_client):
    c = make_client(max_body_bytes=200)
    r = c.post("/alerts", json=webhook(am_alert()), headers=AUTH)
    assert r.status_code == 413


def test_too_many_alerts_is_413(make_client, store):
    c = make_client(max_alerts_per_request=2)
    r = c.post("/alerts", json=webhook(am_alert("a"), am_alert("b"), am_alert("c")), headers=AUTH)
    assert r.status_code == 413
    assert store.jobs == {}


# --- backpressure and outages ----------------------------------------------

def test_full_queue_is_503_with_retry_after(make_client, store):
    c = make_client(max_queued_jobs=1)
    assert c.post("/alerts", json=webhook(am_alert("a")), headers=AUTH).status_code == 202
    r = c.post("/alerts", json=webhook(am_alert("b")), headers=AUTH)
    assert r.status_code == 503
    assert r.headers["Retry-After"] == "30"
    assert len(store.jobs) == 1


def test_filtered_only_batch_is_accepted_even_when_queue_full(make_client, store):
    c = make_client(max_queued_jobs=1)
    c.post("/alerts", json=webhook(am_alert("a")), headers=AUTH)
    r = c.post("/alerts", json=webhook(am_alert("b", status="resolved")), headers=AUTH)
    assert r.status_code == 202


def test_store_outage_is_503(client, store):
    store.available = False
    r = client.post("/alerts", json=webhook(am_alert()), headers=AUTH)
    assert r.status_code == 503


# --- manual trigger -----------------------------------------------------------

def test_investigate_always_creates_a_new_job(client, store):
    body = {"labels": {"alertname": "KubePodCrashLooping", "namespace": "default", "severity": "info"}}
    r1 = client.post("/investigate", json=body, headers=AUTH)
    r2 = client.post("/investigate", json=body, headers=AUTH)
    assert (r1.status_code, r2.status_code) == (202, 202)
    assert r1.json()["job_id"] != r2.json()["job_id"]
    assert store.jobs[1].source == "manual"
    assert store.jobs[1].alert.fingerprint == store.jobs[2].alert.fingerprint


def test_investigate_requires_alertname(client):
    r = client.post("/investigate", json={"labels": {"namespace": "default"}}, headers=AUTH)
    assert r.status_code == 422


def test_investigate_rejects_unknown_fields(client):
    r = client.post("/investigate", json={"labels": {"alertname": "X"}, "extra": 1}, headers=AUTH)
    assert r.status_code == 422


# --- health and metrics -------------------------------------------------------

def test_healthz(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_readyz_follows_the_store(client, store):
    assert client.get("/readyz").status_code == 200
    store.available = False
    assert client.get("/readyz").status_code == 503


def test_metrics_count_outcomes_and_requests(client):
    client.post("/alerts", json=webhook(am_alert("a"), am_alert("b", status="resolved")), headers=AUTH)
    client.post("/alerts", json=webhook(am_alert("a")), headers=AUTH)
    client.post("/alerts", json=webhook(am_alert("a")))  # 401
    text = client.get("/metrics").text
    assert 'ingest_alerts_total{outcome="enqueued"} 1.0' in text
    assert 'ingest_alerts_total{outcome="duplicate"} 1.0' in text
    assert 'ingest_alerts_total{outcome="filtered_resolved"} 1.0' in text
    assert 'ingest_requests_total{code="202",endpoint="/alerts"} 2.0' in text
    assert 'ingest_requests_total{code="401",endpoint="/alerts"} 1.0' in text


def test_truncated_alerts_are_counted(client):
    client.post("/alerts", json=webhook(am_alert(), truncated=4), headers=AUTH)
    assert "ingest_truncated_alerts_total 4.0" in client.get("/metrics").text
