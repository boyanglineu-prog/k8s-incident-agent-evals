"""Prometheus metrics for the ingest server itself."""

from prometheus_client import CollectorRegistry, Counter, Gauge


class IngestMetrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.registry = registry
        self.alerts = Counter(
            "ingest_alerts_total",
            "Alerts received, by outcome (enqueued, duplicate, filtered_<reason>).",
            ["outcome"],
            registry=registry,
        )
        self.requests = Counter(
            "ingest_requests_total",
            "Requests to the write endpoints, by endpoint and HTTP status.",
            ["endpoint", "code"],
            registry=registry,
        )
        self.truncated = Counter(
            "ingest_truncated_alerts_total",
            "Alerts Alertmanager left out of a webhook (truncatedAlerts).",
            registry=registry,
        )
        self.queue_depth = Gauge(
            "ingest_queue_depth",
            "Queued jobs, as last seen by this replica.",
            registry=registry,
        )
