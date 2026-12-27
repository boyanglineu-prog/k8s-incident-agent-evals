"""The ingest HTTP API.

POST /alerts       Alertmanager webhook (v4). Splits, filters, dedupes, enqueues.
POST /investigate  One alert by hand (replay, demo). Always a new job.
GET  /healthz      Liveness: the process answers.
GET  /readyz       Readiness: the job store answers.
GET  /metrics      Prometheus metrics of this server.

Status codes are chosen for Alertmanager, which retries 5xx and not 4xx:
401/413/422 mean "resending will not help"; 503 means "try again later".
"""

import hmac
import logging
import uuid
from collections import Counter
from typing import TypeVar

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest
from pydantic import BaseModel, ValidationError

from ingest.alerts import Alert, AlertmanagerWebhook, ManualAlert
from ingest.config import Settings
from ingest.filters import filter_reason
from ingest.metrics import IngestMetrics
from ingest.store import JobStore, NewJob, StoreUnavailable

log = logging.getLogger("ingest")

M = TypeVar("M", bound=BaseModel)

WRITE_ENDPOINTS = ("/alerts", "/investigate")
RETRY_AFTER_S = "30"


class QueueFull(Exception):
    pass


def create_app(
    settings: Settings, store: JobStore, registry: CollectorRegistry | None = None
) -> FastAPI:
    metrics = IngestMetrics(registry or CollectorRegistry())
    app = FastAPI(
        title="incident-agent ingest", docs_url=None, redoc_url=None, openapi_url=None
    )

    def require_auth(authorization: str | None = Header(default=None)) -> None:
        if settings.auth_disabled:
            return
        expected = settings.token.get_secret_value().encode()
        scheme, _, presented = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            presented.encode(), expected
        ):
            raise HTTPException(
                401,
                "invalid or missing bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    async def read_body(request: Request, model: type[M]) -> M:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > settings.max_body_bytes:
            raise HTTPException(413, f"body over {settings.max_body_bytes} bytes")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > settings.max_body_bytes:
                raise HTTPException(413, f"body over {settings.max_body_bytes} bytes")
        try:
            return model.model_validate_json(bytes(body))
        except ValidationError as e:
            raise HTTPException(
                422,
                e.errors(include_url=False, include_input=False, include_context=False),
            )

    def admit(alerts: list[Alert], source: str) -> dict:
        """Filter and enqueue. Runs in a worker thread (the store is blocking)."""
        filtered: Counter[str] = Counter()
        candidates: list[NewJob] = []
        for a in alerts:
            # A hand-given alert is an explicit request: no filtering.
            reason = filter_reason(a, settings) if source == "alertmanager" else None
            if reason:
                filtered[reason] += 1
                metrics.alerts.labels(f"filtered_{reason}").inc()
                continue
            key = a.dedupe_key if source == "alertmanager" else f"manual:{uuid.uuid4()}"
            candidates.append(NewJob(dedupe_key=key, alert=a, source=source))

        if candidates:
            depth = store.queued_count()
            metrics.queue_depth.set(depth)
            # Allow one batch of overshoot; refuse once the queue is at the cap.
            if depth >= settings.max_queued_jobs:
                raise QueueFull(f"{depth} jobs queued (cap {settings.max_queued_jobs})")

        enqueued: list[int] = []
        duplicates = 0
        for job in candidates:
            result = store.enqueue(job)
            if result.created:
                enqueued.append(result.job_id)
                metrics.alerts.labels("enqueued").inc()
                log.info(
                    "enqueued job %d %s fingerprint=%s",
                    result.job_id,
                    job.alert.alertname,
                    job.alert.fingerprint,
                )
            else:
                duplicates += 1
                metrics.alerts.labels("duplicate").inc()
        return {
            "enqueued": enqueued,
            "duplicates": duplicates,
            "filtered": dict(filtered),
        }

    async def admit_or_503(alerts: list[Alert], source: str) -> dict:
        try:
            return await run_in_threadpool(admit, alerts, source)
        except QueueFull as e:
            log.warning("backpressure: %s", e)
            raise HTTPException(
                503, "queue full", headers={"Retry-After": RETRY_AFTER_S}
            )
        except StoreUnavailable as e:
            log.error("job store unavailable: %s", e)
            raise HTTPException(
                503, "job store unavailable", headers={"Retry-After": RETRY_AFTER_S}
            )

    @app.middleware("http")
    async def count_requests(request: Request, call_next):
        response = await call_next(request)
        if request.url.path in WRITE_ENDPOINTS:
            metrics.requests.labels(request.url.path, str(response.status_code)).inc()
        return response

    @app.post("/alerts", status_code=202, dependencies=[Depends(require_auth)])
    async def receive_alerts(request: Request) -> dict:
        payload = await read_body(request, AlertmanagerWebhook)
        if len(payload.alerts) > settings.max_alerts_per_request:
            raise HTTPException(
                413, f"over {settings.max_alerts_per_request} alerts in one request"
            )
        if payload.truncatedAlerts:
            metrics.truncated.inc(payload.truncatedAlerts)
            log.warning(
                "Alertmanager truncated %d alerts (group %s)",
                payload.truncatedAlerts,
                payload.groupKey,
            )
        alerts = [Alert.from_alertmanager(a) for a in payload.alerts]
        summary = await admit_or_503(alerts, "alertmanager")
        return {"received": len(alerts), **summary}

    @app.post("/investigate", status_code=202, dependencies=[Depends(require_auth)])
    async def investigate(request: Request) -> dict:
        manual = await read_body(request, ManualAlert)
        summary = await admit_or_503([Alert.from_manual(manual)], "manual")
        return {"job_id": summary["enqueued"][0]}

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        try:
            await run_in_threadpool(store.ping)
        except StoreUnavailable:
            return JSONResponse({"status": "job store unavailable"}, status_code=503)
        return JSONResponse({"status": "ready"})

    @app.get("/metrics")
    async def prometheus_metrics() -> Response:
        return Response(
            generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST
        )

    return app
