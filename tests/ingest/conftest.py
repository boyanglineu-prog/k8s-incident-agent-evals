import pytest
from fastapi.testclient import TestClient

from ingest.app import create_app
from ingest.config import Settings
from ingest.store import InMemoryJobStore

TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def am_alert(
    fingerprint="aaaa000000000001",
    alertname="KubePodCrashLooping",
    status="firing",
    namespace="default",
    severity="warning",
    starts_at="2026-12-24T10:00:00Z",
    **labels,
):
    lab = {"alertname": alertname, "namespace": namespace, "severity": severity, **labels}
    return {
        "status": status,
        "labels": {k: v for k, v in lab.items() if v is not None},
        "annotations": {"summary": "pod restarting"},
        "startsAt": starts_at,
        "endsAt": "0001-01-01T00:00:00Z",
        "generatorURL": "http://prometheus/graph",
        "fingerprint": fingerprint,
    }


def webhook(*alerts, status="firing", truncated=0):
    return {
        "version": "4",
        "groupKey": '{}:{alertname="KubePodCrashLooping"}',
        "truncatedAlerts": truncated,
        "status": status,
        "receiver": "incident-agent",
        "groupLabels": {},
        "commonLabels": {},
        "commonAnnotations": {},
        "externalURL": "http://alertmanager",
        "alerts": list(alerts),
    }


@pytest.fixture
def make_settings():
    def _make(**overrides):
        return Settings(_env_file=None, token=TOKEN, **overrides)

    return _make


@pytest.fixture
def store():
    return InMemoryJobStore()


@pytest.fixture
def make_client(store, make_settings):
    def _make(**overrides):
        return TestClient(create_app(make_settings(**overrides), store))

    return _make


@pytest.fixture
def client(make_client):
    return make_client()
