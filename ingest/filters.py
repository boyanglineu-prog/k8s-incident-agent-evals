"""Which alerts are worth an investigation."""

from ingest.alerts import Alert
from ingest.config import Settings


def filter_reason(alert: Alert, settings: Settings) -> str | None:
    """Return why the alert is dropped, or None to investigate it."""
    if alert.status != "firing":
        return "resolved"
    if alert.alertname in settings.ignore_alertnames:
        return "ignored_alertname"
    if alert.namespace and alert.namespace in settings.ignore_namespaces:
        return "ignored_namespace"
    if settings.allowed_severities and alert.severity not in settings.allowed_severities:
        return "severity"
    return None
